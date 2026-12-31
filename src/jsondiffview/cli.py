"""Click command, output selection and process exit codes."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence

import click

from . import report
from .api import _match_keys, _Pair, _select
from .model import ArrayMode, ColorMode, JsonDiffError, View
from .pointers import validate_pointer
from .streams import (
    _BrokenOutput,
    _pacify_stdout,
    _read_input,
    _source_name,
    _write_chunks,
    _write_control_stdout,
    _write_diagnostic,
    _write_stderr,
    color_enabled,
)


def _control(context: click.Context, parameter: click.Parameter, value: bool) -> None:
    if not value or context.resilient_parsing:
        return
    if parameter.name == "version":
        from . import __version__

        text = f"jdv {__version__}"
    elif parameter.name == "schema":
        from importlib.resources import files

        text = files("jsondiffview").joinpath("report.schema.json").read_text("utf-8")
    else:
        text = context.get_help()
    _write_control_stdout(text.rstrip("\n") + "\n")
    context.exit()


class _Command(click.Command):
    """Group the actual Click help records so option syntax stays in sync."""

    def format_options(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        options = {param.name: param for param in self.get_params(ctx)}
        for title, names in (
            ("Output", ("output", "view", "color", "quiet")),
            ("Comparison", ("at", "ignore", "array_mode", "match_key")),
            ("Reports", ("no_values", "limit", "offset", "schema")),
            ("Reference", ("help", "version")),
        ):
            with formatter.section(title):
                formatter.write_dl(
                    [
                        record
                        for name in names
                        if (record := options[name].get_help_record(ctx)) is not None
                    ]
                )


@click.command(
    name="jdv",
    cls=_Command,
    add_help_option=False,
    epilog=(
        "\b\n"
        "Examples:\n"
        "  jdv before.json after.json\n"
        "  jdv -k uuid --ignore '/items/*/time' before.json after.json\n"
        "  jdv -f paths --at /services before.json after.json\n"
        "  jdv -f json --no-values --limit 10 - after.json\n"
        "  jdv -f json --offset 1 --limit 1 before.json after.json\n\n"
        "Reports go to stdout. JSON and stat also print on equality. "
        "JSON reports use jsondiffview/v1 with counts, omitted and changes. "
        "Page by change, using the same inputs and comparison options.\n\n"
        "\b\n"
        "Exit codes:\n"
        "  0  Equal. Text mode writes a notice to stderr unless quiet.\n"
        "  1  Different. The comparison succeeded.\n"
        "  2  Invalid options, invalid JSON or I/O error. Check stderr."
    ),
)
@click.argument("old_json", metavar="OLD_JSON")
@click.argument("new_json", metavar="NEW_JSON")
@click.option(
    "-f",
    "--format",
    "output",
    type=click.Choice(["text", "paths", "stat", "json"]),
    metavar="FORMAT",
    default="text",
    help="text (default), paths (JSON Pointers), stat (counts) or json (for tools).",
)
@click.option(
    "-v",
    "--view",
    type=click.Choice([view.value for view in View]),
    metavar="VIEW",
    help="Text context: summary, review (default) or full.",
)
@click.option(
    "--at",
    metavar="POINTER",
    default="",
    help="Select the same JSON Pointer in both inputs before matching.",
)
@click.option(
    "--ignore",
    multiple=True,
    metavar="POINTER",
    help=(
        "Skip an absolute object field before --at. "
        "Use * for every array entry. Repeat for more fields."
    ),
)
@click.option(
    "--array-mode",
    type=click.Choice([mode.value for mode in ArrayMode]),
    metavar="MODE",
    default=ArrayMode.MATCH.value,
    help="match (default) follows items by key or value. index compares positions.",
)
@click.option(
    "-k",
    "--match-key",
    metavar="FIELD",
    multiple=True,
    help=(
        "Repeat in priority order to replace id, key, name, title. Only for match mode."
    ),
)
@click.option(
    "--limit",
    type=click.IntRange(min=0),
    metavar="N",
    help="Show up to N changes in paths or json. Counts stay exact.",
)
@click.option(
    "--offset",
    type=click.IntRange(min=0),
    metavar="N",
    help="Skip the first N changes in paths or json.",
)
@click.option(
    "--no-values",
    is_flag=True,
    help="Omit old, new and match.value. Paths remain. JSON only.",
)
@click.option(
    "-c",
    "--color",
    type=click.Choice([mode.value for mode in ColorMode]),
    metavar="MODE",
    default=ColorMode.AUTO.value,
    help="Text color: auto (default), always or never.",
)
@click.option(
    "-q",
    "--quiet",
    is_flag=True,
    help="Only set the exit code and report errors. Skip matching and rendering.",
)
@click.option(
    "--schema",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_control,
    help="Print the JSON report schema and exit. No inputs needed.",
)
@click.option(
    "--version",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_control,
    help="Show the version and exit.",
)
@click.option(
    "-h",
    "--help",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_control,
    help="Show this message and exit.",
)
def command(
    old_json: str,
    new_json: str,
    output: str,
    view: str | None,
    at: str,
    ignore: tuple[str, ...],
    array_mode: str,
    match_key: tuple[str, ...],
    limit: int | None,
    offset: int | None,
    no_values: bool,
    color: str,
    quiet: bool,
) -> int:
    """Review changes between two UTF-8 JSON files, before and after.

    Use - for one input to read stdin. Object order is ignored. Array order
    and number types matter. Duplicate object keys are errors.
    """

    if old_json == new_json == "-":
        raise click.UsageError("OLD_JSON and NEW_JSON cannot both use stdin.")
    if quiet and output != "text":
        raise click.UsageError("--quiet cannot be combined with a report format.")
    if output != "json" and no_values:
        raise click.UsageError("--no-values requires --format json.")
    if output not in {"json", "paths"} and (limit is not None or offset is not None):
        raise click.UsageError("--limit and --offset require --format paths or json.")
    offset = offset or 0
    if offset > sys.maxsize or (limit is not None and limit > sys.maxsize):
        raise click.UsageError(f"--limit and --offset must be at most {sys.maxsize}.")
    if output != "text" and view is not None:
        raise click.UsageError("--view applies only to --format text.")

    mode = ArrayMode(array_mode)
    keys = _match_keys(match_key or None, mode)
    validate_pointer(at)
    for pointer in ignore:
        validate_pointer(pointer, field=True)
    # Parse each document before reading the next one. In particular a bad
    # old file must fail without blocking on stdin for the new document.
    pair = _Pair.from_selections(
        _select(_read_input(old_json), _source_name(old_json), at, ignore),
        _select(_read_input(new_json), _source_name(new_json), at, ignore),
        at,
    )
    if quiet:
        return 0 if pair.equal() else 1

    result = pair.compare(keys, mode)
    if output == "json":
        _write_chunks(
            report.json_chunks(
                result._tree, values=not no_values, offset=offset, limit=limit
            )
        )
    elif output == "stat":
        _write_chunks((report.stat_line(result._tree),))
    elif output == "paths":
        _write_chunks(report.path_lines(result._tree, offset=offset, limit=limit))
    elif result.equal:
        _write_stderr(
            "No semantic differences.\n",
            failure_message="unable to write the equality notice.",
        )
    else:
        use_color = color_enabled(ColorMode(color), sys.stdout, os.environ)
        _write_chunks(result._text(View(view or View.REVIEW), color=use_color))
    return 0 if result.equal else 1


def main(args: Sequence[str] | None = None) -> int:
    """Translate expected failures to a single diagnostic and exit code 2."""

    try:
        result = command.main(
            args=None if args is None else list(args),
            prog_name="jdv",
            standalone_mode=False,
            windows_expand_args=False,
        )
    except click.ClickException as error:
        message = error.format_message()
        if isinstance(error, (click.MissingParameter, click.NoSuchOption)):
            message += " Try 'jdv --help'."
        _write_diagnostic(message)
        return 2
    except click.Abort:
        _write_diagnostic("operation aborted.")
        return 2
    except _BrokenOutput:
        _pacify_stdout()
        return 2
    except JsonDiffError as error:
        _write_diagnostic(str(error))
        return 2
    return int(result or 0)
