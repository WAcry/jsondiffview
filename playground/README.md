# Try jsondiffview

[Open the browser playground](https://wacry.github.io/jsondiffview/) or run
these commands from this directory with `jdv` installed.

## Follow a service through a move

In [before](deploy-before.json) the worker is second. In [after](deploy-after.json)
it is first, and its port changed from 9000 to 9001.

```sh
jdv deploy-before.json deploy-after.json
jdv -f stat deploy-before.json deploy-after.json
jdv -f paths deploy-before.json deploy-after.json
```

```text
5 changes (1 added, 1 removed, 2 modified, 1 moved)
```

```text
> "/services/1" -> "/services/0"
~ "/services/1/port" -> "/services/0/port"
~ "/message"
+ "/retries"
- "/debug"
```

`>` marks a move, `~` an edit, `+` an addition and `-` a removal. Text reviews
also show `[-old-][+new+]` within a line and `…` for omitted context.
The review is for reading. The JSON report below is for programs.
Neither is a patch to apply.

## Choose what to compare

```sh
jdv --at /services deploy-before.json deploy-after.json
jdv --ignore '/services/*/port' deploy-before.json deploy-after.json
jdv -k uuid custom-key-before.json custom-key-after.json
jdv --array-mode index deploy-before.json deploy-after.json
```

- `--at` selects the same absolute [JSON Pointer](https://www.rfc-editor.org/rfc/rfc6901.html)
  on each side before array matching. Use `~1` for `/` and `~0` for `~`.
  A missing target on one side counts as an addition or removal. A target
  missing on both sides is an error. Report paths stay absolute.
- `--ignore` removes an object field before selection and matching. Repeat
  the flag for several fields. `*` ranges over array elements and is a
  literal key on objects. Missing fields are harmless. Removing the root or
  individual array elements is an error. Ignoring an ID can change how
  objects match.
- Matching tries `id`, `key`, `name`, then `title`. Repeated `-k FIELD` options
  replace that list in order. A non-null scalar ID must be unique on both
  sides. A lower-priority field cannot override conflicting IDs. Unique
  exact values can also move. Repeated values can align in sequence, but
  they cannot prove a move. Ambiguous edits may appear as an addition and
  a removal. Large repetitive arrays use bounded alignment work.
- Use `--array-mode index` for coordinates or vectors. It compares each
  position in every array and disables move detection. Omit `-k` in this mode.

## Get a report for a script or agent

```sh
jdv -f json --no-values --limit 10 deploy-before.json deploy-after.json
jdv -f json --offset 1 --limit 1 deploy-before.json deploy-after.json
jdv --schema
```

The second command returns the worker's port change. Keep the same inputs
and matching options when paging. `--at /services/0/port` would compare
the API's original port with the worker's new port.

```json
{
  "schema": "jsondiffview/v1",
  "equal": false,
  "values": true,
  "counts": {"added": 1, "removed": 1, "modified": 2, "moved": 1, "total": 5},
  "offset": 1,
  "omitted": 4,
  "changes": [
    {
      "kind": "modified",
      "old_path": "/services/1/port",
      "new_path": "/services/0/port",
      "old_type": "integer",
      "new_type": "integer",
      "old": 9000,
      "new": 9001
    }
  ]
}
```

- A whole added, removed or type-replaced subtree is one change. A move
  includes `match` evidence and precedes edits inside the item. It does
  not repeat the whole item. A move describes a change of relative order.
- The root path is `""`. A missing side has a null path and type and no
  value field. A present JSON null has type `"null"`.
- `--no-values` omits `old`, `new` and `match.value`. Key names and paths
  remain visible. Numeric values retain their original spelling on the wire.
- `--offset` skips changes from zero. `--limit` caps records, including
  `--limit 0` for counts only. `counts` always covers the entire comparison.
  `omitted` counts skipped records on both sides of the page. These options
  bound neither input memory nor the byte length of an individual record.
  See the [JSON Schema](../src/jsondiffview/report.schema.json).

### Exit codes and streams

`0` means equal. `1` means differences were found successfully. `2` means an
option, input or output error. Check the status before reading a report.
A closed output pipe also returns `2` and may be silent.

In a POSIX shell, keep `1` separate from command failures.

```sh
status=0
jdv -f json deploy-before.json deploy-after.json > report.json || status=$?
case "$status" in
  0) echo "Equal" ;;
  1) echo "Review report.json" ;;
  *) exit "$status" ;;
esac
```

JSON and stat always print to stdout on success. Equal inputs produce
empty paths output, or a text notice on stderr in the default mode.
`-q` skips matching and output, keeping errors and the same exit codes.
Use `-` for one input to read stdin and `--` before paths starting with `-`.
Use `python -m jsondiffview` as an alternative to `jdv`.

## Python

```python
from pathlib import Path
from jsondiffview import compare

result = compare(
    Path("deploy-before.json").read_bytes(),
    Path("deploy-after.json").read_bytes(),
    at="/services",
)
print(result.counts)
for change in result.changes(values=False):
    print(change["kind"], change["old_path"], change["new_path"])
print(result.render(view="summary"), end="")
```

`compare` takes JSON text or UTF-8 bytes. Options include `at`, `ignore`,
`match_keys` (a list of names) and `array_mode`. Catch `jsondiffview.InputError`
for bad input. `result.equal` is a boolean. `.changes()` yields independent
records with `int` and `Decimal` values. `.to_json()` returns the same report
as the CLI. Both accept `values`, `offset` and `limit`.

## More examples

```sh
jdv -v summary context-before.json context-after.json
jdv -v full context-before.json context-after.json
jdv strings-before.json strings-after.json
jdv matching-before.json matching-after.json
jdv -q equal.json equal.json
jdv invalid-duplicate-key.json equal.json
```

`review` keeps neighboring context. `summary` hides unchanged runs and
previews large added or removed subtrees. `full` expands structural context.
All three bound long string excerpts. Use a JSON report for complete
changed values. `--color auto` checks the terminal and `NO_COLOR`. Force
`always` or `never` to override it.

Object order and whitespace between tokens do not matter. Array order
does. `1`, `1.0`, `true` and `"1"` are distinct. `1.0` and `1e0` compare equal.
Inputs must be UTF-8 JSON with unique object keys. One leading BOM is
accepted. Limits are 256 nested containers, 4,300 integer digits and
10,000 characters per decimal or exponent form. Non-finite numbers and
values that convert to infinity in binary64 are rejected.
