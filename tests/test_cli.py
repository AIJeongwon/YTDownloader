from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from ytdownloader import cli
from ytdownloader.cli_process import ProcessTreeError
from ytdownloader.__main__ import main as app_main
from ytdownloader.job_files import create_job_document, save_job_file
from ytdownloader.models import MediaKind
from ytdownloader.tools import ToolPaths
from ytdownloader.updater import UpdateResult
from ytdownloader.validation import build_request


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.output = self.root / "결과"
        self.output.mkdir()
        self.job = self.root / "작업.ytdjob"
        self.url = "https://youtu.be/abcdefghijk"
        self.tools = ToolPaths(*(self.root / name for name in (
            "yt-dlp.exe", "ffmpeg.exe", "ffprobe.exe", "deno.exe",
        )))
        self.write_job([("첫 구간", "00:01:00", "00:02:00")])
        self.stdout = StringIO()
        self.stderr = StringIO()
        self.enterContext(redirect_stdout(self.stdout))
        self.enterContext(redirect_stderr(self.stderr))
        self.discover = self.enterContext(patch("ytdownloader.cli.discover_tools", return_value=self.tools))
        self.update = self.enterContext(patch(
            "ytdownloader.cli.YtDlpUpdater.ensure_latest",
            return_value=UpdateResult(True, False, "yt-dlp 준비 완료"),
        ))
        self.capture_patcher = patch("ytdownloader.cli._capture", return_value=self.video_info())
        self.capture = self.capture_patcher.start()
        self.addCleanup(self.capture_patcher.stop)

    def write_job(self, segments: list[tuple[str, str, str]]) -> None:
        save_job_file(self.job, create_job_document(self.url, segments))

    def arguments(self, *extra: str) -> list[str]:
        return ["--job", str(self.job), "--output", str(self.output), *extra]

    def video_info(self, *, duration=600, live_status="was_live") -> bytes:
        return json.dumps({
            "id": "abcdefghijk", "title": "방송", "channel": "채널",
            "duration": duration, "live_status": live_status,
        }).encode()

    @staticmethod
    def media_info(*, duration=60, streams=("video", "audio"), format_name="mov,mp4") -> bytes:
        return json.dumps({
            "format": {"duration": str(duration), "format_name": format_name},
            "streams": [{"codec_type": name} for name in streams],
        }).encode()

    def request(self, media_kind=MediaKind.VIDEO):
        return build_request(
            url=self.url, output_directory=str(self.output), media_kind=media_kind,
            max_height=None, start_time="00:01:00", end_time="00:02:00",
            cookie_file="", file_stem="첫 구간",
        )

    def test_download_route_does_not_start_gui(self) -> None:
        with patch.dict("sys.modules", {"PySide6": None}), patch(
            "ytdownloader.cli.main", return_value=0,
        ) as main:
            self.assertEqual(app_main(["download", *self.arguments()]), 0)
        main.assert_called_once_with(self.arguments())

    def test_later_output_conflict_prevents_every_download(self) -> None:
        self.write_job([("첫 구간", "100", "200"), ("둘째 구간", "300", "400")])
        (self.output / "둘째 구간.mp4").write_bytes(b"existing")
        with patch("ytdownloader.cli._download") as download:
            self.assertEqual(cli.main(self.arguments()), 1)
        download.assert_not_called()
        self.capture.assert_not_called()
        self.update.assert_not_called()

    def test_omitted_output_uses_existing_app_setting(self) -> None:
        from PySide6.QtCore import QSettings

        with patch("PySide6.QtCore.QSettings") as settings_class, patch(
            "ytdownloader.cli._download", return_value=self.output / "첫 구간.mp4",
        ) as download:
            settings_class.Status = QSettings.Status
            settings_class.return_value.status.return_value = QSettings.Status.NoError
            settings_class.return_value.value.return_value = str(self.output)
            self.assertEqual(cli.main(["--job", str(self.job)]), 0)
        settings_class.assert_called_once_with("YTDownloader", "YTDownloader")
        settings_class.return_value.value.assert_called_once_with("outputDirectory", "", str)
        self.assertEqual(download.call_args.args[0].output_directory, self.output.resolve())

    def test_explicit_output_does_not_read_or_modify_app_setting(self) -> None:
        with patch("ytdownloader.cli._saved_output_directory") as saved:
            self.assertEqual(cli.main(self.arguments("--check-only")), 0)
        saved.assert_not_called()

    def test_missing_or_stale_app_setting_stops_before_network(self) -> None:
        from PySide6.QtCore import QSettings

        missing = self.root / "삭제된 폴더"
        for saved in ("", str(missing), "상대경로"):
            with self.subTest(saved=saved), patch("PySide6.QtCore.QSettings") as settings_class:
                settings_class.Status = QSettings.Status
                settings_class.return_value.status.return_value = QSettings.Status.NoError
                settings_class.return_value.value.return_value = saved
                self.assertEqual(cli.main(["--job", str(self.job)]), 1)
        self.assertFalse(missing.exists())
        self.update.assert_not_called()
        self.capture.assert_not_called()

    def test_unreadable_app_setting_reports_error(self) -> None:
        from PySide6.QtCore import QSettings

        with patch("PySide6.QtCore.QSettings") as settings_class:
            settings_class.Status = QSettings.Status
            settings_class.return_value.status.return_value = QSettings.Status.AccessError
            settings_class.return_value.value.return_value = ""
            self.assertEqual(cli.main(["--job", str(self.job)]), 1)
        self.assertIn("읽을 수 없습니다", self.stderr.getvalue())
        self.capture.assert_not_called()

    def test_out_of_range_segment_prevents_download(self) -> None:
        self.capture.return_value = self.video_info(duration=100)
        with patch("ytdownloader.cli._download") as download:
            self.assertEqual(cli.main(self.arguments()), 1)
        download.assert_not_called()
        self.assertIn("영상 길이", self.stderr.getvalue())

    def test_live_or_unknown_duration_is_rejected(self) -> None:
        for duration, status in ((None, "post_live"), (600, "is_live")):
            with self.subTest(duration=duration, status=status):
                self.capture.return_value = self.video_info(duration=duration, live_status=status)
                with patch("ytdownloader.cli._download") as download:
                    self.assertEqual(cli.main(self.arguments()), 1)
                download.assert_not_called()

    def test_check_only_checks_duration_without_update_or_download(self) -> None:
        with patch("ytdownloader.cli._download") as download:
            self.assertEqual(cli.main(self.arguments("--check-only")), 0)
        self.update.assert_not_called()
        download.assert_not_called()
        self.capture.assert_called_once()

    def test_empty_job_cannot_download_entire_broadcast(self) -> None:
        self.write_job([])
        self.assertEqual(cli.main(self.arguments()), 1)
        self.capture.assert_not_called()

    def test_failure_stops_remaining_segments(self) -> None:
        self.write_job([("첫 구간", "100", "200"), ("둘째 구간", "300", "400")])
        with patch("ytdownloader.cli._download", side_effect=cli.CliError("첫 구간 실패")) as download:
            self.assertEqual(cli.main(self.arguments()), 1)
        self.assertEqual(download.call_count, 1)
        self.assertNotIn("작업 완료", self.stdout.getvalue())

    def test_quality_and_format_are_forwarded(self) -> None:
        with patch("ytdownloader.cli._download", return_value=self.output / "첫 구간.mp3") as download:
            self.assertEqual(cli.main(self.arguments("--format", "mp3", "--quality", "1080")), 0)
        request = download.call_args.args[0]
        self.assertEqual(request.media_kind, MediaKind.AUDIO)
        self.assertEqual(request.max_height, 1080)

    def test_verification_requires_both_streams_correct_duration_and_format(self) -> None:
        request = self.request()
        (self.output / "첫 구간.mp4").write_bytes(b"media")
        for payload in (
            self.media_info(streams=("video",)), self.media_info(duration=3),
            self.media_info(duration="nan"), self.media_info(format_name="matroska,webm"),
        ):
            with self.subTest(payload=payload):
                self.capture.return_value = payload
                with self.assertRaises(cli.CliError):
                    cli._verify_media(request, self.tools)
        self.capture.return_value = self.media_info(duration=60.05)
        self.assertEqual(cli._verify_media(request, self.tools), self.output / "첫 구간.mp4")

    def test_success_removes_owned_temp_after_verification(self) -> None:
        request = self.request()
        process = MagicMock()
        process.stdout = StringIO("progress=end\n")
        process.wait.return_value = 0
        self.capture.return_value = self.media_info()

        with patch("ytdownloader.cli.managed_process") as managed:
            def start():
                (managed.call_args.kwargs["cwd"] / "첫 구간.mp4").write_bytes(b"media")
                return process

            managed.return_value.__enter__.side_effect = start
            path = cli._download(request, self.tools)
        self.assertEqual(path, self.output / "첫 구간.mp4")
        self.assertEqual(path.read_bytes(), b"media")
        self.assertEqual(list(self.output.glob(".ytdownloader-segment-*")), [])

    def test_output_collision_preserves_existing_and_verified_staged_files(self) -> None:
        request = self.request()
        process = MagicMock()
        process.stdout = StringIO("")
        process.wait.return_value = 0
        self.capture.return_value = self.media_info()
        target = self.output / "첫 구간.mp4"
        target.write_bytes(b"another video with the same duration")
        with patch("ytdownloader.cli.managed_process") as managed:
            def start():
                (managed.call_args.kwargs["cwd"] / target.name).write_bytes(b"new video")
                return process

            managed.return_value.__enter__.side_effect = start
            with self.assertRaisesRegex(cli.CliError, "저장 경로 충돌"):
                cli._download(request, self.tools)
        self.assertEqual(target.read_bytes(), b"another video with the same duration")
        staged = list(self.output.glob(".ytdownloader-segment-*/첫 구간.mp4"))
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0].read_bytes(), b"new video")

    def test_verification_failure_does_not_leave_final_output(self) -> None:
        process = MagicMock()
        process.stdout = StringIO("")
        process.wait.return_value = 0
        self.capture.return_value = self.media_info(duration=2)
        with patch("ytdownloader.cli.managed_process") as managed:
            def start():
                (managed.call_args.kwargs["cwd"] / "첫 구간.mp4").write_bytes(b"invalid video")
                return process

            managed.return_value.__enter__.side_effect = start
            with self.assertRaisesRegex(cli.CliError, "길이 불일치"):
                cli._download(self.request(), self.tools)
        self.assertFalse((self.output / "첫 구간.mp4").exists())
        self.assertEqual(len(list(self.output.glob(".ytdownloader-segment-*/첫 구간.mp4"))), 1)

    def test_failed_download_retains_temp_and_does_not_verify(self) -> None:
        process = MagicMock()
        process.stdout = StringIO("ERROR: failed\n")
        process.wait.return_value = 1
        with patch("ytdownloader.cli.managed_process") as managed:
            managed.return_value.__enter__.return_value = process
            with self.assertRaises(cli.CliError):
                cli._download(self.request(), self.tools)
        self.capture.assert_not_called()
        self.assertEqual(len(list(self.output.glob(".ytdownloader-segment-*"))), 1)

    def test_interrupt_terminates_process_and_preserves_temp(self) -> None:
        process = MagicMock()
        process.stdout.__iter__.side_effect = KeyboardInterrupt
        with patch("ytdownloader.cli.managed_process") as managed:
            managed.return_value.__enter__.return_value = process
            with self.assertRaises(KeyboardInterrupt):
                cli._download(self.request(), self.tools)
        self.assertEqual(managed.return_value.__exit__.call_args.args[0], KeyboardInterrupt)
        self.assertEqual(len(list(self.output.glob(".ytdownloader-segment-*"))), 1)

    def test_capture_timeout_terminates_process(self) -> None:
        self.capture_patcher.stop()
        process = MagicMock()
        process.communicate.side_effect = subprocess.TimeoutExpired("yt-dlp", 90)
        with patch("ytdownloader.cli.managed_process") as managed:
            managed.return_value.__enter__.return_value = process
            with self.assertRaises(subprocess.TimeoutExpired):
                cli._capture(["yt-dlp"], timeout=90)
        self.assertEqual(managed.return_value.__exit__.call_args.args[0], subprocess.TimeoutExpired)

    def test_unconfirmed_process_termination_is_failure_not_cancelled(self) -> None:
        with patch(
            "ytdownloader.cli._download", side_effect=ProcessTreeError("하위 프로세스 종료 확인 실패"),
        ):
            self.assertEqual(cli.main(self.arguments()), 1)
        self.assertIn("작업 실패", self.stderr.getvalue())
        self.assertNotIn("작업 중단", self.stderr.getvalue())

    def test_redirected_output_uses_utf8_for_status_and_unicode_titles(self) -> None:
        program = r'''
import json
from pathlib import Path
import sys
from unittest.mock import patch
from ytdownloader.cli import main
from ytdownloader.tools import ToolPaths
from ytdownloader.updater import UpdateResult
root = Path(sys.argv[2])
tools = ToolPaths(root / 'yt-dlp.exe', root / 'ffmpeg.exe', root / 'ffprobe.exe', None)
payload = json.dumps({'id': 'abcdefghijk', 'title': 'test', 'channel': 'test', 'duration': 600, 'live_status': 'was_live'}).encode()
with patch('ytdownloader.cli.discover_tools', return_value=tools), patch('ytdownloader.cli._capture', return_value=payload), patch('ytdownloader.cli.YtDlpUpdater.ensure_latest', return_value=UpdateResult(True, False, 'ready')), patch('ytdownloader.cli._download', return_value=root / 'clip.mp4'):
    raise SystemExit(main(['--job', sys.argv[1], '--output', str(root)]))
'''
        self.write_job([("Jörqer 日本語", "100", "200")])
        for encoding in ("cp949", "cp1252"):
            with self.subTest(encoding=encoding):
                result = subprocess.run(
                    [sys.executable, "-c", program, str(self.job), str(self.output)],
                    env=dict(os.environ, PYTHONIOENCODING=encoding),
                    capture_output=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                output = result.stdout.decode("utf-8")
                self.assertIn("수집 시작", output)
                self.assertIn("Jörqer 日本語", output)
                self.assertNotIn("\ufffd", output)


if __name__ == "__main__":
    unittest.main()
