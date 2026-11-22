"""Upload and queue regressions without invoking FFmpeg or a paid API."""

import json
import shutil
import unittest
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import dual_routes, routes
from api.schemas import DualCodingResult
from core import history
from core.auth import AuthUser, require_user
from tasks import dual_manager


class UploadQueueTests(unittest.TestCase):
    def setUp(self):
        temporary_directory = TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        storage = Path(temporary_directory.name)
        self.uploads_dir = storage / "uploads"
        self.jobs_dir = storage / "jobs"
        self.user = AuthUser(user_id="queue-user", username="Queue user")
        self.manager = dual_manager.DualJobManager(self.jobs_dir)

    @contextmanager
    def client(self, run_job):
        @asynccontextmanager
        async def lifespan(_app):
            self.manager.start_worker()
            try:
                yield
            finally:
                self.manager.stop_worker()

        app = FastAPI(lifespan=lifespan)
        app.include_router(routes.router, prefix="/api")
        app.include_router(dual_routes.router, prefix="/api")
        app.dependency_overrides[require_user] = lambda: self.user
        with ExitStack() as stack:
            stack.enter_context(patch.object(routes, "JOBS_DIR", self.jobs_dir))
            stack.enter_context(patch.object(dual_routes, "JOBS_DIR", self.jobs_dir))
            stack.enter_context(patch.object(dual_routes, "UPLOADS_DIR", self.uploads_dir))
            stack.enter_context(patch.object(dual_routes, "dual_job_manager", self.manager))
            stack.enter_context(patch.object(dual_manager, "run_dual_processing_job", run_job))
            yield stack.enter_context(TestClient(app))

    def upload(self, client, content, filename="lesson.mp4"):
        response = client.post("/api/dual/upload", files={"file": (filename, content, "video/mp4")})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["status"], "pending")
        return payload["job_id"]

    def history(self, client):
        response = client.get("/api/history")
        self.assertEqual(response.status_code, 200, response.text)
        return {item["job_id"]: item for item in response.json()}

    def save_result(self, manager, job_id, video_name, jobs_dir):
        result = DualCodingResult(
            job_id=job_id, video_name=video_name, total_duration=0.0, units=[],
        )
        (jobs_dir / job_id / "dual_result.json").write_text(result.model_dump_json(), encoding="utf-8")
        manager.set_done(job_id, result)

    def test_fifo_survives_failure_and_deletes_waiting_jobs(self):
        started = Queue()
        release_first = Event()
        finished = Queue()

        def run_job(manager, job_id, video_path, video_name, jobs_dir):
            content = Path(video_path).read_bytes()
            started.put((job_id, video_path, content))
            if content == b"first":
                if not release_first.wait(5):
                    raise RuntimeError("test failed to release the first job")
                raise RuntimeError("synthetic processing failure")
            self.save_result(manager, job_id, video_name, jobs_dir)
            finished.put(job_id)

        with self.client(run_job) as client, self.assertLogs(dual_manager.logger, level="ERROR") as logs:
            try:
                first = self.upload(client, b"first")
                first_job = started.get(timeout=5)
                self.assertEqual((first_job[0], first_job[2]), (first, b"first"))

                removed_history = self.upload(client, b"removed through history")
                second = self.upload(client, b"second")
                removed_dual = self.upload(client, b"removed through dual")
                third = self.upload(client, b"third")
                items = self.history(client)
                self.assertEqual(items[first]["status"], "processing")
                self.assertEqual(items[second]["status"], "pending")
                self.assertEqual(items[third]["video_name"], "lesson.mp4")

                for prefix, waiting in (("/api/history", removed_history), ("/api/dual/jobs", removed_dual)):
                    with self.subTest(route=prefix):
                        active_response = client.delete(f"{prefix}/{first}")
                        self.assertEqual(active_response.status_code, 409, active_response.text)
                        waiting_response = client.delete(f"{prefix}/{waiting}")
                        self.assertEqual(waiting_response.status_code, 200, waiting_response.text)

                self.assertEqual(set(self.history(client)), {first, second, third})
                self.assertEqual(
                    {path.read_bytes() for path in self.uploads_dir.iterdir()},
                    {b"first", b"second", b"third"},
                )
                with self.assertRaises(Empty):
                    started.get(timeout=0.15)
            finally:
                release_first.set()

            second_job = started.get(timeout=5)
            third_job = started.get(timeout=5)
            self.assertEqual((second_job[0], second_job[2]), (second, b"second"))
            self.assertEqual((third_job[0], third_job[2]), (third, b"third"))
            self.assertEqual(len({first_job[1], second_job[1], third_job[1]}), 3)
            self.assertEqual([finished.get(timeout=5), finished.get(timeout=5)], [second, third])
            self.assertEqual(
                {job_id: item["status"] for job_id, item in self.history(client).items()},
                {first: "failed", second: "done", third: "done"},
            )
            failed_progress = client.get(f"/api/dual/jobs/{first}/progress")
            self.assertEqual(failed_progress.status_code, 200, failed_progress.text)
            self.assertEqual(json.loads(failed_progress.text.removeprefix("data: "))["status"], "failed")
        self.assertTrue(any("synthetic processing failure" in entry for entry in logs.output))

    def test_large_upload_is_read_in_one_mebibyte_chunks(self):
        chunk_size = 1024 * 1024
        content = b"a" * chunk_size + b"b" * chunk_size + b"end"
        reads = []
        received = Queue()
        original_copy = shutil.copyfileobj

        def track_copy(source, destination, length=0):
            with patch.object(source, "read", wraps=source.read) as read:
                original_copy(source, destination, length=length)
                reads.extend(call.args[0] for call in read.call_args_list)

        def run_job(manager, job_id, video_path, video_name, jobs_dir):
            uploaded_content = Path(video_path).read_bytes()
            self.save_result(manager, job_id, video_name, jobs_dir)
            received.put(uploaded_content)

        with self.client(run_job) as client, patch.object(shutil, "copyfileobj", track_copy):
            self.upload(client, content)
            self.assertEqual(received.get(timeout=5), content)
            self.assertEqual(reads, [chunk_size] * 4)

    def test_startup_recovers_waiting_work_and_marks_interrupted_work_failed(self):
        self.uploads_dir.mkdir()
        for job_id, status, queued_at in (
            ("late-job", "pending", 3),
            ("pending-job", "pending", 2),
            ("interrupted-job", "processing", 1),
        ):
            video = self.uploads_dir / f"{job_id}.mp4"
            video.write_bytes(job_id.encode())
            history.write_job_meta(
                self.jobs_dir, job_id, user_id=self.user.user_id, video_name="lesson.mp4",
                video_path=str(video), status=status,
                extra={"job_type": "dual", "queued_at_ns": queued_at},
            )
        partial = DualCodingResult(
            job_id="interrupted-job", video_name="lesson.mp4", total_duration=5.0,
            units=[], complete=False,
        )
        (self.jobs_dir / "interrupted-job" / "dual_result.json").write_text(
            partial.model_dump_json(), encoding="utf-8",
        )
        ran = Queue()

        def run_job(manager, job_id, video_path, video_name, jobs_dir):
            self.save_result(manager, job_id, video_name, jobs_dir)
            ran.put((job_id, Path(video_path).read_bytes()))

        with self.client(run_job) as client:
            self.assertEqual(ran.get(timeout=5), ("pending-job", b"pending-job"))
            self.assertEqual(ran.get(timeout=5), ("late-job", b"late-job"))
            with self.assertRaises(Empty):
                ran.get(timeout=0.15)
            items = self.history(client)
            self.assertEqual(items["pending-job"]["status"], "done")
            self.assertEqual(items["late-job"]["status"], "done")
            self.assertEqual(items["interrupted-job"]["status"], "failed")
            result = client.get("/api/dual/jobs/interrupted-job/result")
            self.assertEqual(result.status_code, 200, result.text)
            self.assertFalse(result.json()["complete"])
            progress = client.get("/api/dual/jobs/interrupted-job/progress")
            self.assertEqual(progress.status_code, 200, progress.text)
            self.assertEqual(json.loads(progress.text.removeprefix("data: "))["status"], "failed")


if __name__ == "__main__":
    unittest.main()
