# Upgrading to jsondiffview 4

The command is still `jdv`. The package and module are still `jsondiffview`.
Python 3.11 or later is required.

## From 3.x

**Check your use of `--quiet`.** In v3, `-q` suppressed the message on equal
inputs and still printed differences. In v4 it skips the review entirely.
Use it when you only need an exit status. Errors still go to stderr.

| Task | Command |
| --- | --- |
| Read differences | `jdv before.json after.json` |
| Check equality without printing a review | `jdv -q before.json after.json` |
| Get a report even on equality | `jdv -f json before.json after.json` |
| Get just the changed paths | `jdv -f paths before.json after.json` |

To keep a v3-style stream in a script, capture stdout from the default
command and handle stderr on exit code `2`. Both `0` (equal) and `1`
(different) mean the comparison succeeded.

### Saved output

Refresh human review snapshots. Array alignment now considers repeated
values alongside identifiable items. It can choose a different move or
avoid reporting moves caused by a deletion. Modified records keep their
identity field visible. Long keys, invisible characters and long strings
have clearer excerpts.

For automation, switch to `-f json` and check `schema == "jsondiffview/v1"`.
`jdv --schema` prints the bundled schema. In Python use
`from jsondiffview import compare, InputError`. See the
[examples and report contract](https://github.com/WAcry/jsondiffview/tree/main/playground).

## From 2.x

Use `python -m jsondiffview` in place of `python -m jdv`. Replace
`--view compact` with `--view summary` and `--view focus` with
`--view review`. The default is `review`. The `full` view is still available.
The import package changed from `jdv` to `jsondiffview` in v3.
