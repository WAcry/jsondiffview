# jsondiffview

See what changed in two JSON files, even when an array item moved and its contents changed.

**[Try it in your browser →](https://wacry.github.io/jsondiffview/)** ·
[Examples and API](https://github.com/WAcry/jsondiffview/tree/main/playground) ·
[Upgrading to v4](https://github.com/WAcry/jsondiffview/blob/main/MIGRATING.md)

![Terminal screenshot of jdv reviewing nested JSON changes, moves, additions, and removals](https://raw.githubusercontent.com/WAcry/jsondiffview/main/playground/jdv-review.png)

## Try it in your terminal

```sh
uvx --from jsondiffview jdv before.json after.json
```

Or install it with `pip install jsondiffview` (Python 3.11+).

```sh
jdv before.json after.json                 # Review the changes
jdv -f json before.json after.json         # Get a report for scripts and agents
jdv --help
```

Exit codes are `0` for equal, `1` for different and `2` for an error.
