from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import functools
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from ytdownloader import cli
from ytdownloader.commands import build_download_arguments
from ytdownloader.models import MediaKind
from ytdownloader.tools import ToolError, discover_tools
from ytdownloader.validation import build_request


class _FixtureHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        """로컬 테스트 요청은 상태 로그에 남기지 않습니다."""


@unittest.skipUnless(os.name == "nt", "Windows CLI 통합 검사")
class CliIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.tools = discover_tools()
        except ToolError as error:
            raise unittest.SkipTest("로컬 FFmpeg·yt-dlp 도구가 있는 환경에서 실행합니다.") from error

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.output = self.root / "결과"
        self.output.mkdir()
        self.make_video(self.root / "source.mp4", "blue")
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(_FixtureHandler, directory=str(self.root)),
        )
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop_server():
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop_server)
        self.info = self.root / "info.json"
        source_url = f"http://127.0.0.1:{self.server.server_port}/source.mp4"
        self.info.write_text(json.dumps({
            "id": "abcdefghijk", "title": "fixture", "extractor": "generic",
            "webpage_url": source_url, "duration": 2,
            "formats": [{
                "format_id": "18", "url": source_url,
                "ext": "mp4", "vcodec": "h264", "acodec": "aac", "height": 96,
            }],
        }), encoding="utf-8")
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

        def fixture_arguments(request, tools, *, temp_directory):
            # 인터넷 영상 대신 로컬 영상 정보만 입력하고 나머지 다운로드 경로는 그대로 검사합니다.
            return build_download_arguments(request, tools, temp_directory=temp_directory)[:-2] + [
                "--load-info-json", str(self.info),
            ]

        self.enterContext(patch("ytdownloader.cli.build_download_arguments", side_effect=fixture_arguments))

    def make_video(self, path, color) -> None:
        subprocess.run([
            str(self.tools.ffmpeg), "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=128x96:r=10",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", "2", "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(path),
        ], capture_output=True, check=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)

    def request(self, media_kind=MediaKind.VIDEO):
        return build_request(
            url="https://youtu.be/abcdefghijk", output_directory=str(self.output),
            media_kind=media_kind, max_height=None, start_time="0", end_time="2",
            cookie_file="", file_stem="Jörqer 구간",
        )

    def test_real_mp4_and_mp3_pipeline_uses_staging_and_cleans_temp(self) -> None:
        for kind, extension in ((MediaKind.VIDEO, "mp4"), (MediaKind.AUDIO, "mp3")):
            with self.subTest(kind=kind):
                path = cli._download(self.request(kind), self.tools)
                self.assertEqual(path, self.output / f"Jörqer 구간.{extension}")
                self.assertGreater(path.stat().st_size, 0)
                self.assertEqual(list(self.output.glob(".ytdownloader-segment-*")), [])

    def test_real_collision_does_not_report_same_duration_existing_video_as_success(self) -> None:
        request = self.request()
        existing = self.output / "Jörqer 구간.mp4"
        self.make_video(existing, "red")
        digest = hashlib.sha256(existing.read_bytes()).digest()
        with self.assertRaisesRegex(cli.CliError, "저장 경로 충돌"):
            cli._download(request, self.tools)
        self.assertEqual(hashlib.sha256(existing.read_bytes()).digest(), digest)
        staged = list(self.output.glob(".ytdownloader-segment-*/Jörqer 구간.mp4"))
        self.assertEqual(len(staged), 1)
        self.assertNotEqual(hashlib.sha256(staged[0].read_bytes()).digest(), digest)
