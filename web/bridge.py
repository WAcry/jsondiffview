"""Render a request with the same comparison and projections as the CLI."""

from __future__ import annotations

import json
from collections.abc import Iterable

from jsondiffview import InputError, compare, report
from jsondiffview.model import View

# Keep a fully valid result or explain how to narrow it. Never truncate JSON.
MAX_OUTPUT = 512 * 1024


def _join(parts: Iterable[str]) -> str:
    length = 0
    chunks = []
    for part in parts:
        length += len(part)
        if length > MAX_OUTPUT:
            raise InputError(
                "This report is too large for the playground. "
                "Try Paths, hide values in JSON, or select a smaller subtree."
            )
        chunks.append(part)
    return "".join(chunks)


def run(payload: str) -> str:
    # Only the UI envelope is decoded here. The input texts never pass
    # through JavaScript's number conversion or duplicate-key handling.
    options = json.loads(payload)
    try:
        result = compare(
            options["before"],
            options["after"],
            at=options.get("at", ""),
            ignore=options.get("ignore", ()),
            array_mode=options.get("mode", "match"),
            match_keys=options.get("keys") or None,
        )
        offset, limit = options.get("offset", 0), options.get("limit")
        match options.get("format", "text"):
            case "json":
                text = _join(
                    report.json_chunks(
                        result._tree,
                        values=options.get("values", True),
                        offset=offset,
                        limit=limit,
                    )
                )
            case "paths":
                text = _join(
                    report.path_lines(result._tree, offset=offset, limit=limit)
                )
            case "stat":
                text = report.stat_line(result._tree)
            case _:
                view = View(options.get("view", "review"))
                text = _join(result._text(view, color=True))
        return json.dumps({"text": text, "counts": result.counts})
    except InputError as error:
        return json.dumps({"error": str(error)})
