"""화면 없이 작업 파일의 구간을 내려받고 결과를 검증합니다."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import replace
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

from .commands import (
    FFmpegProgressEstimator,
    build_download_arguments,
    build_ffmpeg_progress,
    parse_ffmpeg_progress_field,
    parse_progress_line,
)
from .job_files import JobFileError, load_job_file
from .cli_process import managed_process
from .models import DownloadRequest, MediaKind
from .temp_files import create_segment_temp_directory, remove_segment_temp_directory
from .tools import ToolError, ToolPaths, discover_tools
from .updater import YtDlpUpdater
from .validation import ValidationError, build_request
from .video_info import (
    VideoInfoError,
    build_video_info_arguments,
    parse_video_info,
    validate_request_durations,
)


class CliError(RuntimeError):
    """명령줄 작업을 중단해야 하는 오류입니다."""


def _saved_output_directory() -> Path:
    """화면을 열지 않고 GUI와 같은 사용자 설정에서 저장 폴더를 읽습니다."""
    from PySide6.QtCore import QSettings

    settings = QSettings("YTDownloader", "YTDownloader")
    saved = settings.value("outputDirectory", "", str)
    if settings.status() != QSettings.Status.NoError:
        raise CliError("기존 저장 폴더 설정을 읽을 수 없습니다. --output으로 저장 폴더를 지정해 주세요.")
    if not saved:
        raise CliError("저장된 폴더 설정이 없습니다. 앱에서 저장 폴더를 지정하거나 --output을 사용해 주세요.")
    directory = Path(saved).expanduser()
    if not directory.is_absolute() or not directory.is_dir():
        raise CliError(f"기존 저장 폴더를 찾을 수 없습니다: {saved}. --output으로 저장 폴더를 지정해 주세요.")
    return directory.resolve()


def _process_options() -> dict:
    """자식 프로세스에 UTF-8 환경과 숨김 실행 설정을 전달합니다."""
    environment = dict(os.environ, PYTHONIOENCODING="utf-8")
    return {
        "stdin": subprocess.DEVNULL,
        "env": environment,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    }


def _configure_output() -> None:
    """파이프와 로그를 포함한 표준 출력을 UTF-8로 통일합니다."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def _capture(arguments: list[str], *, timeout: int) -> bytes:
    """정보 조회의 종료 시간과 최종 응답 크기를 검사합니다."""
    with managed_process(
        arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_process_options()
    ) as process:
        output, errors = process.communicate(timeout=timeout)
        if process.returncode:
            detail = errors[-4096:].decode("utf-8", errors="replace").strip()
            raise CliError(f"정보 조회 실패: {detail or process.returncode}")
    if not output or len(output) > 64 * 1024:
        raise CliError("정보 조회 응답 크기가 올바르지 않습니다.")
    return output


def _verify_media(request: DownloadRequest, tools: ToolPaths) -> Path:
    """실제 파일의 형식, 영상·음성 스트림과 구간 길이를 확인합니다."""
    extension = "mp3" if request.media_kind is MediaKind.AUDIO else "mp4"
    path = request.output_directory / f"{request.file_stem}.{extension}"
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise CliError(f"저장 파일을 확인할 수 없습니다: {path}")
    payload = _capture(
        [
            str(tools.ffprobe), "-v", "error", "-show_entries",
            "format=duration,format_name:stream=codec_type", "-of", "json", str(path),
        ],
        timeout=30,
    )
    try:
        document = json.loads(payload)
        media_format = document["format"]
        duration = float(media_format["duration"])
        streams = {stream["codec_type"] for stream in document["streams"]}
        formats = set(media_format["format_name"].split(","))
    except (KeyError, TypeError, ValueError) as error:
        raise CliError(f"저장 파일 정보를 해석할 수 없습니다: {path}") from error
    required_streams = {"audio"} if extension == "mp3" else {"video", "audio"}
    if extension not in formats or not required_streams.issubset(streams):
        raise CliError(f"저장 파일의 형식 또는 영상·음성을 확인할 수 없습니다: {path}")
    expected = request.end_seconds - request.start_seconds
    if not math.isfinite(duration) or duration <= 0 or abs(duration - expected) > 1:
        raise CliError(f"저장 파일 길이 불일치: 예상 {expected:g}초, 실제 {duration:g}초: {path}")
    return path


def _download(request: DownloadRequest, tools: ToolPaths) -> Path:
    """전용 폴더에서 구간을 검증한 뒤 기존 파일을 덮어쓰지 않고 저장합니다."""
    temporary = create_segment_temp_directory(request.output_directory)
    staged_request = replace(request, output_directory=temporary.path)
    arguments = build_download_arguments(staged_request, tools, temp_directory=temporary.path)
    fields: dict[str, str] = {}
    estimator = FFmpegProgressEstimator()
    recent_lines: deque[str] = deque(maxlen=20)
    last_report = 0.0
    try:
        with managed_process(
            [str(tools.yt_dlp), *arguments],
            cwd=temporary.path,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_process_options(),
        ) as process:
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue
                progress = parse_progress_line(line)
                field = parse_ffmpeg_progress_field(line)
                if field is not None:
                    fields[field[0]] = field[1]
                    if field[0] == "progress":
                        speed = estimator.update(fields)
                        progress = build_ffmpeg_progress(
                            fields, request.end_seconds - request.start_seconds,
                            estimated_speed=speed,
                        )
                else:
                    recent_lines.append(line[:2048])
                if progress is not None and time.monotonic() - last_report >= 5:
                    print(f"수집 중: {request.file_stem} · {progress[1]}", flush=True)
                    last_report = time.monotonic()
            returncode = process.wait()
        if returncode:
            raise CliError(f"다운로드 실패(종료 코드 {returncode}):\n" + "\n".join(recent_lines))
        staged_path = _verify_media(staged_request, tools)
        path = request.output_directory / staged_path.name
        try:
            # Windows의 이름 변경은 대상이 이미 있으면 덮어쓰지 않고 실패합니다.
            staged_path.rename(path)
        except FileExistsError as error:
            raise CliError(f"저장 경로 충돌: 이미 같은 이름의 파일이 있습니다: {path}") from error
    except BaseException:
        print(f"임시 파일 보존: {temporary.path}", file=sys.stderr, flush=True)
        raise
    remove_segment_temp_directory(temporary)
    return path


def main(arguments: list[str] | None = None) -> int:
    """작업 파일 전체를 먼저 검사한 뒤 구간을 순서대로 저장합니다."""
    _configure_output()
    parser = argparse.ArgumentParser(description="YTDownloader 구간 작업 파일 실행")
    parser.add_argument("--job", type=Path, required=True, help="실행할 .ytdjob 작업 파일")
    parser.add_argument("--output", type=Path, help="저장 폴더 지정, 생략하면 앱에 저장된 경로 사용")
    parser.add_argument("--format", choices=("mp4", "mp3"), default="mp4", help="저장 형식")
    parser.add_argument(
        "--quality", choices=("best", "2160", "1440", "1080", "720", "480"),
        default="best", help="최대 영상 높이, 기본값은 최고 화질",
    )
    parser.add_argument("--cookies", default="", help="선택적인 Netscape 쿠키 파일")
    parser.add_argument("--check-only", action="store_true", help="영상 길이와 입력만 검사")
    options = parser.parse_args(arguments)
    try:
        document = load_job_file(options.job)
        if not document.segments:
            raise CliError("CLI에는 시작·종료 시간이 등록된 구간 작업 파일이 필요합니다.")
        if options.output is None:
            options.output = _saved_output_directory()
        else:
            options.output.mkdir(parents=True, exist_ok=True)
        media_kind = MediaKind.AUDIO if options.format == "mp3" else MediaKind.VIDEO
        requests = [
            build_request(
                url=document.url, output_directory=str(options.output), media_kind=media_kind,
                max_height=None if options.quality == "best" else int(options.quality),
                start_time=segment.start, end_time=segment.end, cookie_file=options.cookies,
                file_stem=segment.title,
            )
            for segment in document.segments
        ]
        if not options.check_only:
            update = YtDlpUpdater().ensure_latest()
            print(update.message, flush=True)
            if not update.ready:
                raise CliError("yt-dlp를 준비하지 못했습니다.")
        tools = discover_tools()
        print("영상 정보 확인 중", flush=True)
        payload = _capture(
            [str(tools.yt_dlp), *build_video_info_arguments(document.url, tools, requests[0].cookie_file)],
            timeout=90,
        )
        info = parse_video_info(payload, document.url)
        if info.duration_seconds is None or info.live_status in {"is_live", "is_upcoming"}:
            raise CliError("종료된 영상의 길이를 확인한 뒤 구간 작업을 실행할 수 있습니다.")
        validate_request_durations(requests, info)
        print(f"검사 완료: 구간 {len(requests)}개 · 저장 폴더 {options.output.resolve()}", flush=True)
        if options.check_only:
            return 0
        for index, request in enumerate(requests, start=1):
            print(f"수집 시작: {index}/{len(requests)} · {request.file_stem}", flush=True)
            path = _download(request, tools)
            print(f"저장 완료: {path}", flush=True)
        print(f"작업 완료: {len(requests)}개", flush=True)
        return 0
    except KeyboardInterrupt:
        print("작업 중단", file=sys.stderr, flush=True)
        return 130
    except (CliError, JobFileError, ToolError, VideoInfoError, ValidationError, OSError,
            subprocess.SubprocessError, RuntimeError) as error:
        print(f"작업 실패: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
