"""Tests for teamode.py startup helpers (ffmpeg probe)."""

import logging
from pathlib import Path

import pytest

import teamode


def test_check_ffmpeg_missing_logs_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(teamode.shutil, "which", lambda name: None)

    with caplog.at_level(logging.WARNING):
        teamode.check_ffmpeg()

    assert teamode.FFMPEG_MISSING_WARNING in caplog.text


def test_check_ffmpeg_present_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(teamode.shutil, "which", lambda name: "/usr/bin/ffmpeg")

    with caplog.at_level(logging.WARNING):
        teamode.check_ffmpeg()

    assert caplog.text == ""


def test_add_file_logging_writes_to_file(tmp_path: Path) -> None:
    path = tmp_path / "teamode.log"
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        teamode.add_file_logging(str(path))
        added = [h for h in root.handlers if h not in before]
        assert len(added) == 1
        logging.getLogger("teamode.test").warning("hello file")
        added[0].flush()
        assert "hello file" in path.read_text(encoding="utf-8")
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
            handler.close()


def test_add_file_logging_empty_path_is_noop() -> None:
    root = logging.getLogger()
    before = list(root.handlers)
    teamode.add_file_logging("")
    assert root.handlers == before
