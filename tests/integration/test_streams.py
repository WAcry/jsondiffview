"""Regression tests for byte offsets, incremental writes, and exit statuses."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from jsondiffview import cli, streams
from jsondiffview.model import OutputError
from jsondiffview.parser import JsonParseError, decode_json_bytes


def test_invalid_utf8_offset_includes_the_bom() -> None:
    with pytest.raises(JsonParseError, match=r"invalid UTF-8 at byte 4\."):
        decode_json_bytes(b'\xef\xbb\xbf"\xff"', "bad.json")


def test_only_one_leading_bom_is_accepted() -> None:
    with pytest.raises(JsonParseError, match="invalid JSON"):
        decode_json_bytes(b"\xef\xbb\xbf\xef\xbb\xbfnull", "bad.json")


@pytest.mark.parametrize(
    ("document", "options", "diagnostic"),
    [
        (b"[", [], "invalid JSON"),
        (b'{"a":[0]}', ["--ignore", "/a/0"], "array"),
    ],
)
def test_invalid_first_document_does_not_wait_for_the_second_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    document: bytes,
    options: list[str],
    diagnostic: str,
) -> None:
    invalid = tmp_path / "bad.json"
    invalid.write_bytes(document)
    stdin = io.StringIO("null")
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stderr", stderr)
    assert cli.main([*options, str(invalid), "-"]) == 2
    assert diagnostic in stderr.getvalue()
    assert stdin.tell() == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows uses the native console")
def test_tty_with_an_ascii_locale_can_display_non_ascii_reviews(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Terminal(io.TextIOWrapper):
        def isatty(self) -> bool:
            return True

    buffer = io.BytesIO()
    terminal = Terminal(buffer, encoding="ascii")
    monkeypatch.setattr(sys, "stdout", terminal)
    streams._write_review('~ "café 🐙"\n')
    assert buffer.getvalue() == '~ "café 🐙"\n'.encode()


class _RecordingBuffer(io.BytesIO):
    def __init__(self) -> None:
        super().__init__()
        self.writes: list[int] = []

    def write(self, data: Any) -> int:
        self.writes.append(len(data))
        return super().write(data)


def test_write_chunks_batches_small_tokens_and_splits_large_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer = _RecordingBuffer()
    stdout = io.TextIOWrapper(buffer, encoding="ascii", newline="\r\n")
    monkeypatch.setattr(sys, "stdout", stdout)
    large = "🐙" * (streams._BATCH_CHARS * 3 + 1)

    def chunks() -> Iterator[str]:
        yield ""
        yield from "a" * 1_024
        yield large
        assert buffer.tell() > 0
        yield "\n"

    streams._write_chunks(chunks())
    assert buffer.getvalue() == ("a" * 1_024 + large + "\n").encode()
    assert max(buffer.writes) <= 4 * streams._BATCH_CHARS
    assert len(buffer.writes) < 10


def test_short_write_stops_consuming_the_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ShortWriter(io.StringIO):
        def write(self, text: str) -> int:
            return len(text) - 1

    def chunks() -> Iterator[str]:
        yield "x" * (streams._BATCH_CHARS * 2)
        pytest.fail("output was requested after a failed write")

    monkeypatch.setattr(sys, "stdout", ShortWriter())
    with pytest.raises(OutputError, match="unable to write"):
        streams._write_chunks(chunks())


@pytest.mark.parametrize(
    ("missing", "args"),
    [
        ("stdin", ["-", "old"]),
        ("stdout", ["old", "new"]),
        ("stdout", ["--version"]),
        ("stderr", ["old", "old"]),
        ("stderr", ["missing", "new"]),
    ],
)
def test_absent_standard_stream_never_reports_a_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str, args: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("old").write_bytes(b"1")
    Path("new").write_bytes(b"2")
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(sys, missing, None)
    assert cli.main(args) == 2
    assert stdout.getvalue() == ""
    if missing == "stdin":
        assert "unable to read input" in stderr.getvalue()
    else:
        assert stderr.getvalue() == ""


def test_closed_stdout_pipe_remains_silent_at_shutdown(tmp_path: Path) -> None:
    (tmp_path / "new").write_bytes(b"2")
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb") as output:
        result = subprocess.run(
            [sys.executable, "-m", "jsondiffview", "-", "new"],
            cwd=tmp_path,
            input=b"1",
            stdout=output,
            stderr=subprocess.PIPE,
            check=False,
        )
    assert result.returncode == 2
    assert result.stderr == b""


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="requires /dev/full")
@pytest.mark.parametrize(
    ("stream", "args"),
    [
        ("stdout", ["-", "new"]),
        ("stdout", ["--format", "json", "-", "new"]),
        ("stdout", ["--help"]),
        ("stderr", ["new", "new"]),
        ("stderr", ["missing", "new"]),
    ],
)
def test_failed_flush_preserves_status_two_at_interpreter_shutdown(
    tmp_path: Path, stream: str, args: list[str]
) -> None:
    (tmp_path / "new").write_bytes(b"2")
    with Path("/dev/full").open("wb") as full:
        result = subprocess.run(
            [sys.executable, "-m", "jsondiffview", *args],
            cwd=tmp_path,
            input=b"1",
            stdout=full if stream == "stdout" else subprocess.PIPE,
            stderr=full if stream == "stderr" else subprocess.PIPE,
            check=False,
        )
    assert result.returncode == 2
    if stream == "stdout":
        assert result.stderr.startswith(b"jdv: error:")
        assert result.stderr.count(b"\n") == 1
    else:
        assert result.stdout == b""
