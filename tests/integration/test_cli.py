from __future__ import annotations

import errno
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Any, BinaryIO

import click
import pytest

import jsondiffview
from jsondiffview import cli, streams
from jsondiffview.model import ColorMode, OutputError
from jsondiffview.parser import CONTAINER_DEPTH_LIMIT, DECIMAL_LEXEME_LIMIT

_ANSI_PATTERN = re.compile(rb"\x1b\[[0-9;]*m")


def run_module(
    arguments: list[str],
    *,
    input_bytes: bytes | None = None,
    cwd: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    if environment is not None:
        env.update(environment)
    return subprocess.run(
        [sys.executable, "-m", "jsondiffview", *arguments],
        input=input_bytes,
        capture_output=True,
        cwd=cwd,
        env=env,
        check=False,
    )


def write_pair(tmp_path: Path, old: bytes, new: bytes) -> tuple[Path, Path]:
    old_path = tmp_path / "old.json"
    new_path = tmp_path / "new.json"
    old_path.write_bytes(old)
    new_path.write_bytes(new)
    return old_path, new_path


def test_project_metadata_exposes_only_current_identity() -> None:
    project_root = Path(__file__).parents[2]
    metadata = tomllib.loads(
        (project_root / "pyproject.toml").read_text(encoding="utf-8")
    )

    assert metadata["project"]["name"] == "jsondiffview"
    assert metadata["project"]["version"].startswith("4.")
    assert metadata["project"]["license"] == "MIT"
    assert metadata["project"]["license-files"] == ["LICENSE"]
    assert metadata["project"]["import-names"] == ["jsondiffview"]
    assert metadata["project"]["scripts"] == {"jdv": "jsondiffview.cli:main"}
    assert metadata["project"]["dependencies"] == [
        "click>=8.5.1,<8.6",
        "regex==2026.12.32",
        "wcwidth==0.9.7",
    ]
    assert metadata["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/jsondiffview"
    ]
    assert (
        metadata["tool"]["hatch"]["build"]["targets"]["wheel"]["core-metadata-version"]
        == "2.5"
    )
    assert (
        metadata["tool"]["hatch"]["build"]["targets"]["sdist"]["core-metadata-version"]
        == "2.5"
    )
    assert metadata["tool"]["hatch"]["build"]["targets"]["sdist"]["include"] == [
        "/LICENSE",
        "/MIGRATING.md",
        "/README.md",
        "/benchmarks",
        "/playground",
        "/pyproject.toml",
        "/src",
        "/tests",
        "/uv.lock",
    ]
    assert (project_root / "LICENSE").is_file()
    assert (project_root / "MIGRATING.md").is_file()
    assert (project_root / "src" / "jsondiffview").is_dir()
    assert not (project_root / "src" / "jdv").exists()
    assert not (project_root / "src" / "jsondiff").exists()
    assert not (project_root / "src" / "jsondiff_review").exists()
    assert importlib.util.find_spec("jsondiffview") is not None
    assert importlib.util.find_spec("jdv") is None
    assert importlib.util.find_spec("jsondiff") is None
    assert importlib.util.find_spec("jsondiff_review") is None


def test_readme_uses_public_screenshot_url() -> None:
    project_root = Path(__file__).parents[2]
    readme = (project_root / "README.md").read_text(encoding="utf-8")
    screenshot = project_root / "playground" / "jdv-review.png"
    screenshot_url = (
        "https://raw.githubusercontent.com/WAcry/jsondiffview/"
        "main/playground/jdv-review.png"
    )
    screenshot_markdown = (
        "![Terminal screenshot of jdv reviewing nested JSON changes, moves, "
        f"additions, and removals]({screenshot_url})"
    )

    assert readme.count(screenshot_markdown) == 1
    assert readme.count("jdv-review.png") == 1
    assert "https://wacry.github.io/jsondiffview/" in readme
    assert "https://github.com/WAcry/jsondiffview/tree/main/playground" in readme
    assert hashlib.sha256(screenshot.read_bytes()).hexdigest() == (
        "08dc7b7dd800bc0f1e09cf1c4b71709601ea55b0efee132f4901cb353ef248ad"
    )


def test_playground_examples_match_installed_commands() -> None:
    playground = Path(__file__).parents[2] / "playground"
    docs = (playground / "README.md").read_text(encoding="utf-8")
    pair = ["deploy-before.json", "deploy-after.json"]
    for fmt in ("paths", "stat"):
        result = run_module(["-f", fmt, *pair], cwd=playground)
        assert result.returncode == 1 and not result.stderr
        assert f"```text\n{result.stdout.decode()}```" in docs
    example = docs.split("```json\n", 1)[1].split("```", 1)[0]
    page = run_module(
        ["-f", "json", "--offset", "1", "--limit", "1", *pair], cwd=playground
    )
    assert page.returncode == 1 and not page.stderr
    assert json.loads(page.stdout) == json.loads(example)


def test_authored_and_installed_versions_agree() -> None:
    project_root = Path(__file__).parents[2]
    metadata = tomllib.loads(
        (project_root / "pyproject.toml").read_text(encoding="utf-8")
    )
    version = metadata["project"]["version"]
    assert distribution_version("jsondiffview") == version
    assert jsondiffview.__version__ == version
    lock = tomllib.loads((project_root / "uv.lock").read_text(encoding="utf-8"))
    assert [p["version"] for p in lock["package"] if p["name"] == "jsondiffview"] == [
        version
    ]


def test_equal_and_quiet_stream_status_contract(tmp_path: Path) -> None:
    old, new = write_pair(tmp_path, b'{"value":1}', b'{"value":1}')

    result = run_module([str(old), str(new)])
    assert result.returncode == 0
    assert result.stdout == b""
    assert result.stderr == b"No semantic differences.\n"

    quiet = run_module(["--quiet", str(old), str(new)])
    assert quiet.returncode == 0
    assert quiet.stdout == b""
    assert quiet.stderr == b""


def test_difference_uses_stdout_lf_and_status_one(tmp_path: Path) -> None:
    old, new = write_pair(
        tmp_path,
        '{"name":"caf\u00e9","count":1}'.encode(),
        '{"name":"caf\u00e9 team","count":2}'.encode(),
    )
    result = run_module(["--color", "never", str(old), str(new)])
    assert result.returncode == 1
    assert result.stderr == b""
    assert b"caf\xc3\xa9" in result.stdout
    assert result.stdout.endswith(b"\n")
    assert b"\r\n" not in result.stdout


def test_stdin_and_optional_bom_follow_the_file_decode_path(tmp_path: Path) -> None:
    _, new = write_pair(
        tmp_path,
        b"unused",
        b'\xef\xbb\xbf{"value":2}',
    )
    result = run_module(["-", str(new)], input_bytes=b'{"value":1}')
    assert result.returncode == 1
    assert b'"value": 1 -> 2' in result.stdout
    assert result.stderr == b""


def test_both_inputs_cannot_use_stdin() -> None:
    result = run_module(["-", "-"], input_bytes=b"{}")
    assert result.returncode == 2
    assert result.stdout == b""
    assert result.stderr == (
        b"jdv: error: OLD_JSON and NEW_JSON cannot both use stdin.\n"
    )


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b'{"id":1,"id":2}', b"duplicate object key"),
        (b"NaN", b"non-finite number"),
        (b"1e999", b"supported finite range"),
        (b'{"broken":}', b"invalid JSON at line"),
        (b'"\xff"', b"invalid UTF-8"),
    ],
)
def test_invalid_inputs_are_concise_status_two_errors(
    tmp_path: Path,
    payload: bytes,
    message: bytes,
) -> None:
    old, new = write_pair(tmp_path, payload, b"null")
    result = run_module([str(old), str(new)])
    assert result.returncode == 2
    assert result.stdout == b""
    assert result.stderr.startswith(b"jdv: error: ")
    assert message in result.stderr
    assert result.stderr.endswith(b"\n")
    assert b"Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            (
                "[" * (CONTAINER_DEPTH_LIMIT + 1)
                + "0"
                + "]" * (CONTAINER_DEPTH_LIMIT + 1)
            ).encode(),
            b"container nesting exceeds",
        ),
        (
            ("0." + "1" * (DECIMAL_LEXEME_LIMIT - 1)).encode(),
            b"decimal lexeme exceeds",
        ),
    ],
)
def test_resource_limit_errors_are_status_two(
    tmp_path: Path,
    payload: bytes,
    message: bytes,
) -> None:
    old, new = write_pair(tmp_path, payload, b"null")
    result = run_module([str(old), str(new)])
    assert result.returncode == 2
    assert result.stdout == b""
    assert message in result.stderr
    assert b"Traceback" not in result.stderr


def test_missing_file_is_a_stable_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    result = run_module([str(missing), str(missing)])
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"input file was not found" in result.stderr


def test_duplicate_match_keys_and_case_sensitive_choices_are_errors(
    tmp_path: Path,
) -> None:
    old, new = write_pair(tmp_path, b"{}", b'{"new":1}')
    duplicate = run_module(["-k", "id", "-k", "id", str(old), str(new)])
    assert duplicate.returncode == 2
    assert b"duplicate --match-key value 'id'" in duplicate.stderr

    long_key = "k" * 1_000
    long_duplicate = run_module(["-k", long_key, "-k", long_key, str(old), str(new)])
    assert long_duplicate.returncode == 2
    assert len(long_duplicate.stderr) < 500
    assert b"920 code points omitted" in long_duplicate.stderr

    invalid_choice = run_module(["--view", "Review", str(old), str(new)])
    assert invalid_choice.returncode == 2
    assert b"Invalid value for '-v' / '--view'" in invalid_choice.stderr

    oversized_choice = "R" * 10_000
    oversized = run_module(["--view", oversized_choice, str(old), str(new)])
    assert oversized.returncode == 2
    assert len(oversized.stderr) < 1_000
    assert b"code points omitted" in oversized.stderr
    assert oversized_choice.encode() not in oversized.stderr


@pytest.mark.parametrize("legacy_view", ["compact", "focus"])
def test_legacy_views_are_hard_errors(
    tmp_path: Path,
    legacy_view: str,
) -> None:
    old, new = write_pair(tmp_path, b"1", b"2")
    result = run_module(["--view", legacy_view, str(old), str(new)])
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"Invalid value for '-v' / '--view'" in result.stderr


def test_custom_match_key_replaces_defaults(tmp_path: Path) -> None:
    old, new = write_pair(
        tmp_path,
        b'[{"id":"old","sku":"x","value":1}]',
        b'[{"id":"new","sku":"x","value":2}]',
    )
    default = run_module([str(old), str(new)])
    custom = run_module(["-k", "sku", str(old), str(new)])
    assert default.returncode == custom.returncode == 1
    assert b"[old 0]" in default.stdout
    assert b"[old 0]" not in custom.stdout
    assert b'"value": 1 -> 2' in custom.stdout


def test_summary_review_and_full_options_change_only_projection(
    tmp_path: Path,
) -> None:
    old, new = write_pair(
        tmp_path,
        b'{"a":0,"b":1,"c":2,"d":3,"e":4}',
        b'{"a":0,"b":1,"c":20,"d":3,"e":4}',
    )
    summary = run_module(["-v", "summary", str(old), str(new)])
    review = run_module(["-v", "review", str(old), str(new)])
    full = run_module(["-v", "full", str(old), str(new)])
    assert summary.returncode == review.returncode == full.returncode == 1
    assert b"2 unchanged fields omitted" in summary.stdout
    assert b"1 unchanged field omitted" in review.stdout
    assert b"omitted" not in full.stdout
    assert b'"c": 2 -> 20' in summary.stdout
    assert b'"c": 2 -> 20' in review.stdout
    assert b'"c": 2 -> 20' in full.stdout


def test_plain_output_is_hash_seed_and_terminal_environment_deterministic(
    tmp_path: Path,
) -> None:
    old, new = write_pair(
        tmp_path,
        (
            b'{"items":["a","b","a","b"],'
            b'"payload":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
            b'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}'
        ),
        (
            b'{"items":["b","a","b","a"],'
            b'"payload":"BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB'
            b'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"}'
        ),
    )
    outputs = []
    for seed, terminal in [("1", "Apple_Terminal"), ("7", "WezTerm"), ("99", "")]:
        result = run_module(
            ["--color", "never", str(old), str(new)],
            environment={
                "PYTHONHASHSEED": seed,
                "TERM_PROGRAM": terminal,
            },
        )
        assert result.returncode == 1
        outputs.append(result.stdout)
    assert outputs[0] == outputs[1] == outputs[2]


def test_representative_plain_stream_baseline_hashes(tmp_path: Path) -> None:
    corpus = Path(__file__).parents[1] / "corpus" / "baseline_hashes.jsonl"
    for line in corpus.read_text(encoding="utf-8").splitlines():
        record: dict[str, Any] = json.loads(line)
        case = tmp_path / record["id"]
        case.mkdir()
        old, new = write_pair(
            case,
            record["old_json"].encode(),
            record["new_json"].encode(),
        )
        old_argument = "-" if record.get("old_stdin") else str(old)
        input_bytes = old.read_bytes() if record.get("old_stdin") else None
        result = run_module(
            [*record["options"], old_argument, str(new)],
            input_bytes=input_bytes,
        )
        assert result.returncode == record["status"], record["id"]
        assert hashlib.sha256(result.stdout).hexdigest() == record["stdout_sha256"], (
            record["id"]
        )
        assert hashlib.sha256(result.stderr).hexdigest() == record["stderr_sha256"], (
            record["id"]
        )


def test_color_always_never_and_auto_no_color(tmp_path: Path) -> None:
    old, new = write_pair(tmp_path, b'{"a":"old"}', b'{"a":"new"}')
    colored = run_module(["-c", "always", str(old), str(new)])
    plain = run_module(["-c", "never", str(old), str(new)])
    automatic = run_module(
        [str(old), str(new)],
        environment={"NO_COLOR": "1"},
    )
    assert b"\x1b[" in colored.stdout
    assert b"\x1b[" not in plain.stdout
    assert b"\x1b[" not in automatic.stdout
    assert _ANSI_PATTERN.sub(b"", colored.stdout) == plain.stdout


@pytest.mark.parametrize(
    ("mode", "tty", "no_color", "expected"),
    [
        (ColorMode.AUTO, True, "", True),
        (ColorMode.AUTO, True, "1", False),
        (ColorMode.AUTO, False, "", False),
        (ColorMode.ALWAYS, False, "1", True),
        (ColorMode.NEVER, True, "", False),
    ],
)
def test_color_policy(
    mode: ColorMode,
    tty: bool,
    no_color: str,
    expected: bool,
) -> None:
    class Stream:
        def isatty(self) -> bool:
            return tty

    assert streams.color_enabled(mode, Stream(), {"NO_COLOR": no_color}) is expected


def test_color_policy_reports_terminal_probe_failures() -> None:
    class BrokenStream:
        def isatty(self) -> bool:
            raise OSError("closed")

    with pytest.raises(OutputError, match="inspect review output"):
        streams.color_enabled(ColorMode.AUTO, BrokenStream(), {})


def test_help_version_and_console_entry_point_do_not_read_inputs() -> None:
    help_result = run_module(["-h"])
    version_result = run_module(["--version"])
    assert help_result.returncode == 0
    assert b"Usage: jdv [OPTIONS] OLD_JSON NEW_JSON" in help_result.stdout
    assert b"-h, --help" in help_result.stdout
    assert help_result.stderr == b""
    assert version_result.returncode == 0
    assert version_result.stdout == f"jdv {jsondiffview.__version__}\n".encode()
    assert version_result.stderr == b""

    for param in cli.command.params:
        if isinstance(param, click.Option):
            for option in param.opts:
                assert option.encode() in help_result.stdout
    for term in (
        b"stdin",
        b"stdout",
        b"stderr",
        b"Exit codes",
        b"jsondiffview/v1",
        b"jdv -f json --no-values --limit 10 - after.json",
        b"1  Different. The comparison succeeded.",
    ):
        assert term in help_result.stdout

    executable = shutil.which("jdv", path=str(Path(sys.executable).parent))
    assert executable is not None
    console = subprocess.run(
        [executable, "--version"],
        capture_output=True,
        check=False,
    )
    assert console.returncode == 0
    assert console.stdout == f"jdv {jsondiffview.__version__}\n".encode()


def test_double_dash_allows_option_like_paths(tmp_path: Path) -> None:
    old = tmp_path / "-old.json"
    new = tmp_path / "-new.json"
    old.write_text("1", encoding="utf-8")
    new.write_text("2", encoding="utf-8")
    result = run_module(["--", old.name, new.name], cwd=tmp_path)
    assert result.returncode == 1
    assert result.stdout == b"~ 1 -> 2\n"


class _BrokenBuffer(io.BytesIO):
    def write(self, _data: Any) -> int:
        raise BrokenPipeError(errno.EPIPE, "closed")


class _BrokenStdout(io.StringIO):
    buffer: BinaryIO = _BrokenBuffer()

    def isatty(self) -> bool:
        return False


def test_windows_einval_pipe_mapping_is_classified_narrowly() -> None:
    error = OSError(errno.EINVAL, "invalid argument")
    assert streams._is_broken_pipe(error) is (os.name == "nt")


def test_broken_stdout_pipe_is_silent_status_two(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new = write_pair(tmp_path, b"1", b"2")
    stdout = _BrokenStdout()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    assert cli.main([str(old), str(new)]) == 2
    assert stderr.getvalue() == ""


def test_preclosed_stdout_is_silent_status_two(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new = write_pair(tmp_path, b"1", b"2")
    stdout = io.StringIO()
    stdout.close()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert cli.main([str(old), str(new)]) == 2
    assert stderr.getvalue() == ""


def test_equality_notice_write_failure_returns_status_two(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new = write_pair(tmp_path, b"1", b"1")
    stdout = io.StringIO()
    stderr = _BrokenStdout()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert cli.main([str(old), str(new)]) == 2
    assert stdout.getvalue() == ""


def test_quiet_suppresses_both_results_and_preserves_errors(tmp_path: Path) -> None:
    old, new = write_pair(tmp_path, b"1", b"2")
    difference = run_module(["--quiet", str(old), str(new)])
    error = run_module(["--quiet", str(tmp_path / "missing"), str(new)])
    assert difference.returncode == 1
    assert difference.stdout == difference.stderr == b""
    assert error.returncode == 2
    assert error.stderr


@pytest.mark.parametrize("view", ["summary", "review", "full"])
def test_duplicate_reorder_has_visible_provenance_and_diff_status(
    tmp_path: Path,
    view: str,
) -> None:
    old, new = write_pair(tmp_path, b'["a","b","a"]', b'["a","a","b"]')
    result = run_module(["--view", view, "--color", "never", str(old), str(new)])
    assert result.returncode == 1
    assert result.stderr == b""
    assert b"moved from $[1] to $[2]" in result.stdout
    assert b"3 unchanged items omitted" not in result.stdout


def test_bidi_usage_error_is_escaped_and_keeps_the_stream_contract() -> None:
    result = run_module(["--view", "invalid\u202eoption", "old.json", "new.json"])
    assert result.returncode == 2
    assert result.stdout == b""
    assert "\u202e".encode() not in result.stderr
    assert b"\\u202e" in result.stderr
    assert result.stderr.count(b"\n") == 1


@pytest.mark.parametrize("view", ["summary", "review", "full"])
def test_zero_width_payload_cannot_expand_cli_output_unboundedly(
    tmp_path: Path,
    view: str,
) -> None:
    giant = "e" + "\u0301" * 100_000
    old, new = write_pair(tmp_path, b"null", json.dumps(giant).encode())
    result = run_module(["--view", view, "--color", "never", str(old), str(new)])
    assert result.returncode == 1
    assert result.stderr == b""
    assert len(result.stdout) < 1_000
    assert b"100001 code points omitted" in result.stdout


def test_machine_reports_equal_inputs_instead_of_printing_a_notice(
    tmp_path: Path,
) -> None:
    before, after = write_pair(tmp_path, b"1.0", b"1.00")
    for output in ("json", "stat", "paths"):
        result = run_module(["-f", output, str(before), str(after)])
        assert result.returncode == 0
        assert result.stderr == b""
        if output == "json":
            payload = json.loads(result.stdout)
            assert payload["equal"] is True
            assert payload["counts"]["total"] == 0
            assert payload["changes"] == []
        elif output == "stat":
            assert (
                result.stdout
                == b"0 changes (0 added, 0 removed, 0 modified, 0 moved)\n"
            )
        else:
            assert result.stdout == b""


def test_all_reports_use_the_same_matching_and_pagination(tmp_path: Path) -> None:
    old, new = write_pair(
        tmp_path,
        b'{"rows":[{"sku":"one"},{"sku":"two","v":1}],"junk":true}',
        b'{"rows":[{"sku":"two","v":2},{"sku":"one"}],"junk":false}',
    )
    options = ["--at", "/rows", "-k", "sku", "--color", "always", str(old), str(new)]
    stat = run_module(["-f", "stat", *options])
    page = ["--offset", "1", "--limit", "1"]
    paths = run_module(["-f", "paths", *page, *options])
    data = run_module(["-f", "json", *page, *options])
    overview = run_module(["-f", "json", "--no-values", *options])
    for result in (stat, paths, data, overview):
        assert result.returncode == 1
        assert result.stderr == b""
        assert b"\x1b" not in result.stdout
    assert stat.stdout == b"2 changes (0 added, 0 removed, 1 modified, 1 moved)\n"
    assert paths.stdout.decode() == (
        '~ "/rows/1/v" -> "/rows/0/v"\n… 1 omitted (2 total)\n'
    )
    assert b"two" not in overview.stdout
    payload = json.loads(data.stdout)
    assert payload["changes"][0]["old"] == 1
    assert payload["changes"][0]["new"] == 2
    assert payload["omitted"] == payload["offset"] == 1
    assert json.loads(overview.stdout)["counts"] == payload["counts"]
    expected = jsondiffview.compare(
        old.read_bytes(), new.read_bytes(), at="/rows", match_keys=["sku"]
    )
    assert expected.to_json(offset=1, limit=1).encode() == data.stdout


def test_zero_limit_counts_the_entire_result_without_payloads(tmp_path: Path) -> None:
    before, after = write_pair(tmp_path, b"{}", b'{"one":null,"two":[3]}')
    result = run_module(["-f", "json", "--limit", "0", str(before), str(after)])
    assert result.returncode == 1 and result.stderr == b""
    payload = json.loads(result.stdout)
    assert payload["equal"] is False
    assert payload["counts"]["added"] == payload["omitted"] == 2
    assert payload["changes"] == []


def test_paths_are_absolute_single_line_json_pointers(tmp_path: Path) -> None:
    before, after = write_pair(tmp_path, b"{}", rb'{"a/\n\u202e~\"":1,"c\ud800":true}')
    paths = run_module(["-f", "paths", str(before), str(after)])
    assert paths.returncode == 1
    assert paths.stdout == b'+ "/a~1\\n\\u202e~0\\""\n+ "/c\\ud800"\n'
    before, after = write_pair(tmp_path, b"[1]", b'{"0":2}')
    mixed = run_module(["-f", "paths", "--at", "/0", str(before), str(after)])
    assert mixed.stdout == b'~ "/0"\n'


def test_quiet_only_decodes_selects_and_compares(tmp_path: Path) -> None:
    old, new = write_pair(
        tmp_path, b'{"services":[{"ts":0}]}', b'{"services":[{"ts":1}]}'
    )
    result = run_module(
        ["-q", "--ignore", "/services/*/ts", "--at", "/services", str(old), str(new)]
    )
    assert result.returncode == 0 and result.stdout == result.stderr == b""
    code = (
        "import sys; from jsondiffview.cli import main; "
        "assert main(sys.argv[1:]) == 1; "
        "assert not {'regex', 'wcwidth', 'jsondiffview.matching', "
        "'jsondiffview.render'} & sys.modules.keys()"
    )
    probe = subprocess.run(
        [sys.executable, "-I", "-c", code, "-q", str(old), str(new)],
        capture_output=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout == probe.stderr == b""


def test_ignore_is_absolute_repeatable_and_applies_to_stdin(tmp_path: Path) -> None:
    _, after = write_pair(
        tmp_path, b"null", b'{"rows":[{"n":2,"clock":2}],"trace":false}'
    )
    result = run_module(
        [
            "-f",
            "json",
            "--array-mode",
            "index",
            "--ignore",
            "/rows/*/clock",
            "--ignore",
            "/trace",
            "-",
            str(after),
        ],
        input_bytes=b'{"rows":[{"n":1,"clock":1}],"trace":true}',
    )
    assert result.returncode == 1 and result.stderr == b""
    (change,) = json.loads(result.stdout)["changes"]
    assert change["kind"] == "modified" and change["new_path"] == "/rows/0/n"


@pytest.mark.parametrize(
    "options",
    [
        ["--limit", "1"],
        ["--offset", "0"],
        ["--no-values"],
        ["--quiet", "-f", "stat"],
        ["--quiet", "-f", "json"],
        ["-f", "paths", "--no-values"],
        ["-f", "stat", "-v", "review"],
        ["-f", "json", "--offset", "-1"],
        ["-f", "json", "--limit", str(sys.maxsize + 1)],
        ["--at", "bad"],
        ["--ignore", "/unknown~2"],
        ["--ignore", ""],
        ["--array-mode", "index", "-k", "id"],
    ],
)
def test_unusable_options_fail_before_input_is_read(options: list[str]) -> None:
    result = run_module([*options, "-", "missing.json"], input_bytes=b"invalid")
    assert result.returncode == 2 and result.stdout == b""
    assert result.stderr.startswith(b"jdv: error:")
    assert all(item not in result.stderr for item in (b"Traceback", b"stdin:"))
    assert result.stderr.count(b"\n") == 1


def test_schema_is_discoverable_without_inputs_and_matches_the_report() -> None:
    schema = run_module(["--schema"])
    assert schema.returncode == 0 and schema.stderr == b""
    assert json.loads(schema.stdout)["properties"]["schema"]["const"] == (
        "jsondiffview/v1"
    )
    empty = run_module([])
    assert empty.returncode == 2 and b"jdv --help" in empty.stderr
