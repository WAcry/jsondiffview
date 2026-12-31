"""CLI input, UTF-8 output, and standard stream failure handling."""

from __future__ import annotations

import errno
import os
import sys
from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Protocol, TextIO

import click

from .model import (
    ColorMode,
    InputError,
    OutputError,
    bounded_diagnostic_text,
    bounded_text_repr,
)

_BATCH_CHARS = 16_384


class _TerminalStream(Protocol):
    def isatty(self) -> bool:
        """Return whether the stream is attached to a terminal."""


class _BrokenOutput(Exception):
    """The downstream stdout consumer closed the pipe."""


def color_enabled(
    mode: ColorMode,
    stdout: _TerminalStream | None,
    environment: Mapping[str, str],
) -> bool:
    """Resolve the explicit color policy without implicit framework behavior."""

    if mode is ColorMode.ALWAYS:
        return True
    if mode is ColorMode.NEVER:
        return False
    if stdout is None:
        raise _BrokenOutput
    try:
        is_terminal = stdout.isatty()
    except ValueError as error:
        raise _BrokenOutput from error
    except OSError as error:
        raise OutputError("unable to inspect review output.") from error
    return is_terminal and not bool(environment.get("NO_COLOR"))


def _source_name(path: str) -> str:
    return "stdin" if path == "-" else bounded_text_repr(path)


def _read_input(path: str) -> bytes:
    if path == "-":
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        if stream is None:
            raise InputError("stdin: unable to read input.")
        try:
            data = stream.read()
        except (OSError, ValueError) as error:
            raise InputError("stdin: unable to read input.") from error
        if isinstance(data, bytes):
            return data
        if not isinstance(data, str):
            raise InputError("stdin: unable to read input.")
        try:
            return data.encode("utf-8")
        except UnicodeEncodeError as error:
            raise InputError("stdin: input is not valid UTF-8 text.") from error

    source = _source_name(path)
    try:
        return Path(path).read_bytes()
    except FileNotFoundError as error:
        raise InputError(f"{source}: input file was not found.") from error
    except IsADirectoryError as error:
        raise InputError(
            f"{source}: expected an input file, found a directory."
        ) from error
    except PermissionError as error:
        raise InputError(f"{source}: permission denied while reading input.") from error
    except (OSError, ValueError) as error:
        raise InputError(f"{source}: unable to read input file.") from error


def _batches(chunks: Iterable[str], *, split: bool = True) -> Iterator[str]:
    """Coalesce small fragments and bound the size of each UTF-8 encoding."""

    pending: list[str] = []
    size = 0
    for chunk in chunks:
        if not chunk:
            continue
        if size and size + len(chunk) > _BATCH_CHARS:
            yield "".join(pending)
            pending.clear()
            size = 0
        if split and len(chunk) >= _BATCH_CHARS:
            for start in range(0, len(chunk), _BATCH_CHARS):
                yield chunk[start : start + _BATCH_CHARS]
        else:
            pending.append(chunk)
            size += len(chunk)
    if pending:
        yield "".join(pending)


def _write(stream: TextIO, chunks: Iterable[str], *, color: bool) -> None:
    # Click translates complete ANSI sequences for the Windows console.
    if os.name == "nt" and stream.isatty():
        for chunk in _batches(chunks, split=False):
            click.echo(chunk, file=stream, nl=False, color=color)
        return

    binary = getattr(stream, "buffer", None)
    if binary is None:
        for text in _batches(chunks):
            if stream.write(text) != len(text):
                raise OSError(errno.EIO, "short text write")
        stream.flush()
        return

    for text in _batches(chunks):
        data = text.encode("utf-8")
        if binary.write(data) != len(data):
            raise OSError(errno.EIO, "short binary write")
    binary.flush()


def _write_stdout(chunks: Iterable[str], failure_message: str) -> None:
    if sys.stdout is None:
        raise _BrokenOutput
    try:
        _write(sys.stdout, chunks, color=True)
    except (OSError, ValueError) as error:
        if isinstance(error, OSError) and _is_broken_pipe(error):
            raise _BrokenOutput from error
        if sys.stdout.closed:
            raise _BrokenOutput from error
        _pacify_stdout()
        raise OutputError(failure_message) from error


def _write_chunks(chunks: Iterable[str]) -> None:
    """Write review or machine output as a single logical stream."""

    _write_stdout(chunks, "unable to write review output.")


def _write_review(text: str) -> None:
    _write_chunks((text,))


def _write_control_stdout(text: str) -> None:
    _write_stdout((text,), "unable to write command output.")


def _is_broken_pipe(error: OSError) -> bool:
    winerror = getattr(error, "winerror", None)
    # CPython can lose the native pipe code and expose EINVAL for this case.
    windows_pipe_without_winerror = (
        os.name == "nt" and error.errno == errno.EINVAL and winerror is None
    )
    return (
        isinstance(error, BrokenPipeError)
        or error.errno == errno.EPIPE
        or winerror in {109, 232}
        or windows_pipe_without_winerror
    )


def _close_failed_stream(stream: TextIO | None) -> None:
    # CPython otherwise retries a failed buffered flush at shutdown, changing
    # the command's exit status to 120 and possibly printing another diagnostic.
    if stream is not None:
        with suppress(OSError, ValueError):
            stream.close()


def _pacify_stdout() -> None:
    _close_failed_stream(sys.stdout)


def _write_diagnostic(message: str) -> None:
    _write_stderr(f"jdv: error: {bounded_diagnostic_text(message)}\n")


def _write_stderr(text: str, *, failure_message: str | None = None) -> None:
    if sys.stderr is None:
        if failure_message is not None:
            raise OutputError(failure_message)
        return
    try:
        _write(sys.stderr, (text,), color=False)
    except (OSError, ValueError) as error:
        _close_failed_stream(sys.stderr)
        if failure_message is not None:
            raise OutputError(failure_message) from error
