"""Offline checks for DashScope file transcription of uploaded videos."""

from email import policy
from email.parser import BytesParser
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

from core import aliyun_asr


MODEL = "qwen-audio-3.1-asr-flash-filetrans"
API_KEY = "fixture-asr-key"
BASE_URL = "https://maas.qianwenaiapi.com/api/v1"
UPLOAD_HOST = "https://dashscope-file-fixture.oss-cn-beijing.aliyuncs.com"
RESULT_URL = "https://dashscope-result-fixture.oss-cn-beijing.aliyuncs.com/result.json?Signature=fixture-result"
UPLOAD_DIR = "dashscope-instant/fixture"
TASK_ID = "fixture-task"
ENCODED_AUDIO = b"ID3" + b"\x00" * 512


class Response(io.BytesIO):
    status = 200

    def getcode(self):
        return self.status


class FileTranscriptionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.video = Path(directory.name) / "classroom.mp4"
        self.video.write_bytes(b"video fixture")
        self.encoded_paths = []
        self.calls = []
        self.task_states = []
        self.uploaded_key = None
        self.artifact = {"transcripts": [{"channel_id": 0, "sentences": [
            {"begin_time": 2500, "end_time": 3200, "text": "再演示。"},
            {"begin_time": 125, "end_time": 1800, "text": " 先讲解。 "},
        ]}]}

        for replacement in (
            patch.multiple(
                aliyun_asr.acfg,
                ALIYUN_ASR_MODEL=MODEL,
                ALIYUN_ASR_BASE_URL=BASE_URL,
                ALIYUN_ASR_LANGUAGE="zh",
                DASHSCOPE_API_KEY=API_KEY,
            ),
            patch.object(aliyun_asr.subprocess, "run", side_effect=self.fake_ffmpeg),
            patch.object(aliyun_asr.urllib.request, "urlopen", side_effect=self.fake_urlopen),
            patch.object(aliyun_asr.time, "sleep"),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

    def fake_ffmpeg(self, command, **kwargs):
        self.assertEqual(command[0], "ffmpeg")
        destination = Path(command[-1])
        destination.write_bytes(ENCODED_AUDIO)
        self.encoded_paths.append(destination)
        return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

    def fake_urlopen(self, request, *args, **kwargs):
        request = Request(request) if isinstance(request, str) else request
        url = urlsplit(request.full_url)
        method = request.get_method()
        headers = {name.lower(): value for name, value in request.header_items()}
        self.calls.append((method, url.path))

        if request.full_url == UPLOAD_HOST:
            self.assertEqual(method, "POST")
            self.assertNotIn("authorization", headers)
            body = request.data
            if hasattr(body, "read"):
                body = body.read()
            elif not isinstance(body, bytes):
                body = b"".join(body)
            self.assertNotIn(API_KEY.encode(), body)
            message = BytesParser(policy=policy.default).parsebytes(
                f"Content-Type: {headers['content-type']}\r\n\r\n".encode() + body
            )
            parts = list(message.iter_parts())
            names = [part.get_param("name", header="content-disposition") for part in parts]
            fields = {name: part.get_payload(decode=True) for name, part in zip(names, parts)}
            self.assertEqual(names[-1], "file")
            self.assertEqual(fields["file"], ENCODED_AUDIO)
            self.assertEqual(fields["x-oss-object-acl"], b"private")
            self.assertEqual(fields["x-oss-forbid-overwrite"], b"true")
            self.assertEqual(fields["OSSAccessKeyId"], b"fixture-oss-key")
            self.assertEqual(fields["Signature"], b"fixture-upload-signature")
            self.assertEqual(fields["policy"], b"fixture-upload-policy")
            self.uploaded_key = fields["key"].decode()
            self.assertTrue(self.uploaded_key.startswith(UPLOAD_DIR + "/"))
            self.assertTrue(self.uploaded_key.endswith(".mp3"))
            return Response()

        if request.full_url == RESULT_URL:
            self.assertEqual(method, "GET")
            self.assertNotIn("authorization", headers)
            return Response(json.dumps(self.artifact).encode())

        self.assertEqual(url.netloc, urlsplit(BASE_URL).netloc)
        self.assertEqual(headers.get("authorization"), f"Bearer {API_KEY}")
        if url.path.endswith("/uploads"):
            self.assertEqual(method, "GET")
            self.assertEqual(parse_qs(url.query), {"action": ["getPolicy"], "model": [MODEL]})
            payload = {"data": {
                "upload_host": UPLOAD_HOST,
                "upload_dir": UPLOAD_DIR,
                "expire_in_seconds": 300,
                "max_file_size_mb": 100,
                "oss_access_key_id": "fixture-oss-key",
                "signature": "fixture-upload-signature",
                "policy": "fixture-upload-policy",
                "x_oss_object_acl": "private",
                "x_oss_forbid_overwrite": "true",
            }}
        elif url.path.endswith("/services/audio/asr/transcription"):
            self.assertEqual(method, "POST")
            self.assertEqual(headers.get("x-dashscope-async"), "enable")
            self.assertEqual(headers.get("x-dashscope-ossresourceresolve"), "enable")
            submission = json.loads(request.data)
            self.assertEqual(submission["model"], MODEL)
            self.assertEqual(submission["input"]["file_urls"], ["oss://" + self.uploaded_key])
            self.assertEqual(submission["parameters"]["language_hints"], ["zh"])
            payload = {"output": {"task_id": TASK_ID, "task_status": "PENDING"}}
        else:
            self.assertEqual((method, url.path), ("GET", f"/api/v1/tasks/{TASK_ID}"))
            payload = {"output": {"task_id": TASK_ID, **self.task_states.pop(0)}}
        return Response(json.dumps(payload).encode())

    def test_video_upload_poll_and_timestamped_result(self):
        self.task_states = [
            {"task_status": "RUNNING"},
            {"task_status": "SUCCEEDED", "results": [{
                "subtask_status": "SUCCEEDED", "transcription_url": RESULT_URL,
            }]},
        ]

        self.assertEqual(aliyun_asr.transcribe_video(str(self.video)), [
            {"start": 0.125, "end": 1.8, "text": "先讲解。"},
            {"start": 2.5, "end": 3.2, "text": "再演示。"},
        ])
        self.assertEqual(self.calls, [
            ("GET", "/api/v1/uploads"),
            ("POST", ""),
            ("POST", "/api/v1/services/audio/asr/transcription"),
            ("GET", f"/api/v1/tasks/{TASK_ID}"),
            ("GET", f"/api/v1/tasks/{TASK_ID}"),
            ("GET", "/result.json"),
        ])
        self.assertTrue(any(path.suffix == ".mp3" for path in self.encoded_paths))
        self.assertTrue(all(not path.exists() for path in self.encoded_paths))

    def test_failed_task_is_not_resubmitted(self):
        self.task_states = [{"task_status": "FAILED", "code": "FILE_DOWNLOAD_FAILED"}]

        with self.assertRaises(aliyun_asr.AliyunASRError):
            aliyun_asr.transcribe(str(self.video))

        self.assertEqual(self.calls, [
            ("GET", "/api/v1/uploads"),
            ("POST", ""),
            ("POST", "/api/v1/services/audio/asr/transcription"),
            ("GET", f"/api/v1/tasks/{TASK_ID}"),
        ])
        self.assertTrue(all(not path.exists() for path in self.encoded_paths))

    def test_sentences_skip_invalid_timings_and_blank_text(self):
        result = {"transcripts": [{"sentences": [
            {"begin_time": 340, "end_time": 1300, "text": "课堂开始。"},
            {"begin_time": -10, "end_time": 100, "text": "负时间"},
            {"begin_time": 100, "end_time": 100, "text": "无时长"},
            {"begin_time": 100, "text": "无结束时间"},
            {"begin_time": 10, "end_time": 90, "text": " \t"},
        ]}]}

        self.assertEqual(aliyun_asr._filetrans_sentences(result), [
            {"start": 0.34, "end": 1.3, "text": "课堂开始。"},
        ])
