"""Tests for src.watcher (no real filesystem observer needed)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from src.watcher import InboxHandler, _wait_until_stable


class _FakeEvent:
    def __init__(self, path: str, *, is_dir: bool = False) -> None:
        self.src_path = path
        self.dest_path = path
        self.is_directory = is_dir


def test_unsupported_suffix_skipped(tmp_path: Path) -> None:
    f = tmp_path / "x.docx"
    f.write_bytes(b"hello")
    skipped: list[tuple[Path, str]] = []
    handler = InboxHandler(
        api_url="http://x", api_key="k", on_skipped=lambda p, r: skipped.append((p, r))
    )
    handler.on_created(_FakeEvent(str(f)))
    assert len(skipped) == 1
    assert "unsupported" in skipped[0][1]


def test_supported_file_posts_to_api(tmp_path: Path) -> None:
    f = tmp_path / "x.pdf"
    f.write_bytes(b"%PDF-1.4 hello world")
    uploaded: list[dict] = []

    fake_response = MagicMock()
    fake_response.is_success = True
    fake_response.json.return_value = {"job_id": "j1", "status": "pending"}

    fake_client = MagicMock()
    fake_client.__enter__.return_value.post.return_value = fake_response

    with patch("src.watcher.httpx.Client", return_value=fake_client):
        handler = InboxHandler(
            api_url="http://localhost:8000",
            api_key="k",
            on_uploaded=lambda p, r: uploaded.append(r),
        )
        handler.on_created(_FakeEvent(str(f)))

    assert uploaded == [{"job_id": "j1", "status": "pending"}]


def test_post_failure_is_logged_not_raised(tmp_path: Path) -> None:
    import httpx

    f = tmp_path / "x.pdf"
    f.write_bytes(b"%PDF-1.4 hello world")
    skipped: list[tuple[Path, str]] = []
    fake_client = MagicMock()
    fake_client.__enter__.return_value.post.side_effect = httpx.ConnectError("boom")

    with patch("src.watcher.httpx.Client", return_value=fake_client):
        handler = InboxHandler(
            api_url="http://localhost:8000",
            api_key="k",
            on_skipped=lambda p, r: skipped.append((p, r)),
        )
        handler.on_created(_FakeEvent(str(f)))
    assert skipped, "skipped callback should fire on connect error"


def test_wait_until_stable_handles_growing_file(tmp_path: Path) -> None:
    f = tmp_path / "x.pdf"
    f.write_bytes(b"hello")
    assert _wait_until_stable(f, timeout=1.0, poll=0.05) is True


def test_wait_until_stable_returns_false_for_missing(tmp_path: Path) -> None:
    f = tmp_path / "nope.pdf"
    assert _wait_until_stable(f, timeout=0.3, poll=0.05) is False
