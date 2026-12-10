from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone

from log_csv_gather.config import AppConfig, ConfigError, load_config
from log_csv_gather.drive import GoogleDriveAdapter
from log_csv_gather.logging_utils import configure_logging
from log_csv_gather.operation_lock import OperationFileLock, OperationLockUnavailable
from log_csv_gather.state import StateRepository
from log_csv_gather.status import render_status
from log_csv_gather.workflows import RunSummary, run_doctor, run_download, run_download_dry_run, run_upload, run_upload_dry_run


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "web":
            from log_csv_gather.web.launcher import launch

            launch(args.config, no_browser=args.no_browser)
            return 0
        if args.command == "status":
            config = load_config(args.config)
            configure_logging(config.state_dir)
            repo = StateRepository(config.state_dir / "state.sqlite")
            print(render_status(config, repo, details=args.details))
            return 0
        with OperationFileLock(args.config):
            config = load_config(args.config)
            configure_logging(config.state_dir)
            return _run_locked_command(args, config, parser)
    except OperationLockUnavailable as exc:
        print(f"busy: {exc}", file=sys.stderr)
        return 3
    except (ConfigError, FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1


def _run_locked_command(args: argparse.Namespace, config: AppConfig, parser: argparse.ArgumentParser) -> int:
    repo = StateRepository(config.state_dir / "state.sqlite")
    if args.command == "upload" and args.dry_run:
        summary = run_upload_dry_run(config, repo, progress_callback=_print_progress, progress_every=config.progress_every)
        print(_summary_line("upload dry-run", summary))
        return 0 if summary.failed_count == 0 and summary.conflict_count == 0 else 2
    drive = GoogleDriveAdapter.from_config(config)
    if args.command == "auth":
        print("Google Drive authentication succeeded.")
        return 0
    if args.command == "doctor":
        result = run_doctor(config, drive)
        print(result.as_line())
        return 0 if result.ok else 2
    if args.command == "upload":
        started_at = _now_iso()
        summary = run_upload(config, drive, repo, progress_callback=_print_progress, progress_every=config.progress_every)
        _record_cli_run(repo, "upload-once", summary, started_at)
        print(_summary_line("upload", summary))
        return 0 if summary.failed_count == 0 and summary.conflict_count == 0 else 2
    if args.command == "download":
        if args.dry_run:
            summary = run_download_dry_run(
                config,
                drive,
                repo,
                progress_callback=_print_progress,
                progress_every=config.progress_every,
            )
            print(_summary_line("download dry-run", summary))
            return 0 if summary.failed_count == 0 and summary.conflict_count == 0 else 2
        started_at = _now_iso()
        summary = run_download(config, drive, repo, progress_callback=_print_progress, progress_every=config.progress_every)
        _record_cli_run(repo, "download-once", summary, started_at)
        print(_summary_line("download", summary))
        return 0 if summary.failed_count == 0 and summary.conflict_count == 0 else 2
    parser.error(f"unknown command: {args.command}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_cli_run(repo: StateRepository, action: str, summary: RunSummary, started_at: str) -> None:
    """예약 작업(스케줄러)으로 실행된 결과도 대시보드의 "마지막 실행"에 보이도록 기록한다."""
    try:
        from log_csv_gather.web.actions import summary_action_result

        repo.upsert_action_result(summary_action_result(action, summary, started_at, _now_iso(), source="scheduler"))
    except Exception:  # 기록 실패가 업로드/다운로드 결과를 바꾸면 안 된다.
        logging.getLogger(__name__).warning("failed to record %s result for dashboard", action, exc_info=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="log-csv-gather")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ["auth", "upload", "download", "status", "doctor", "web"]:
        command_parser = subparsers.add_parser(command)
        command_parser.add_argument("--config", required=True, help="Path to YAML config file")
        if command in {"upload", "download"}:
            command_parser.add_argument(
                "--dry-run",
                action="store_true",
                help="Preview work without uploading, downloading, or recording results",
            )
        if command == "status":
            command_parser.add_argument("--details", action="store_true", help="Show conflict details")
        if command == "web":
            command_parser.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically")
    return parser


def _summary_line(name: str, summary: object) -> str:
    line = (
        f"{name}: processed={summary.processed_count} success={summary.success_count} "
        f"skipped={summary.skipped_count} failed={summary.failed_count} "
        f"conflict={summary.conflict_count}"
    )
    deferred = (
        int(getattr(summary, "current_day_deferred_count", 0)),
        int(getattr(summary, "unstable_deferred_count", 0)),
        int(getattr(summary, "invalid_name_count", 0)),
        int(getattr(summary, "invalid_content_count", 0)),
        int(getattr(summary, "legacy_ignored_count", 0)),
    )
    if any(deferred):
        line += (
            f" current_day_deferred={deferred[0]} unstable_deferred={deferred[1]}"
            f" invalid_name={deferred[2]} invalid_content={deferred[3]}"
            f" legacy_ignored={deferred[4]}"
        )
    return line


def _print_progress(progress: object) -> None:
    print(progress_line(progress))


def progress_line(progress: object) -> str:
    if isinstance(progress, dict):
        message = progress.get("message")
        if message:
            return str(message)
        phase = progress.get("phase", "progress")
        current = progress.get("current")
        total = progress.get("total")
        return f"{phase}: {current}/{total}"
    return str(progress)
