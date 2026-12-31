"""Compare two installed jdv commands, including process startup and all I/O.

Run with python benchmarks/benchmark_cli.py /path/to/old/jdv /path/to/new/jdv.
Results are observations. They do not select product behavior or gate tests.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path


def cases() -> Iterator[tuple[str, object, object, list[str]]]:
    yield "small", {"port": 80}, {"port": 8080}, []
    items = [{"id": i, "spec": {"active": True, "replicas": 3}} for i in range(20_000)]
    yield "equal", items, items, []
    changed = items.copy()
    changed[10_000] = {"id": 10_000, "spec": {"active": True, "replicas": 4}}
    yield "identity", items, changed, []
    yield "rotation", ["a", "b"] * 1_000, ["b", "a"] * 1_000, []
    yield (
        "long-string",
        "A" * 100_000 + "OLD" + "B" * 100_000,
        ("A" * 100_000 + "NEW" + "B" * 100_000),
        [],
    )
    old = dict.fromkeys((f"item_{i:06d}" for i in range(50_000)), False)
    new = dict.fromkeys(old, True)
    yield "wide", old, new, []
    # In v4 this case deliberately changes the output contract.
    yield "wide-quiet", old, new, ["--quiet"]


def _run(command: list[str], expected: int) -> tuple[float, tuple[int, str]]:
    start = time.perf_counter_ns()
    result = subprocess.run(command, capture_output=True, check=False)
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    assert result.returncode == expected, (command, result.returncode, result.stderr)
    if expected == 1:
        assert not result.stderr
    return elapsed, (len(result.stdout), hashlib.sha256(result.stdout).hexdigest())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executables", nargs="+", type=Path)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--case", action="append")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    commands = [str(path.resolve()) for path in args.executables]
    versions = [
        subprocess.check_output([cmd, "--version"], text=True).strip()
        for cmd in commands
    ]
    with tempfile.TemporaryDirectory(prefix="jdv-cli-") as directory:
        before, after = Path(directory) / "before.json", Path(directory) / "after.json"
        for name, old, new, options in cases():
            if args.case and name not in args.case:
                continue
            before.write_text(json.dumps(old), encoding="utf-8")
            after.write_text(json.dumps(new), encoding="utf-8")
            status = 0 if name == "equal" else 1
            runs = [
                [cmd, "--color", "never", *options, str(before), str(after)]
                for cmd in commands
            ]
            # Warm all interpreters and files. Alternate execution order to
            # reduce the effect of transient changes in machine load.
            outputs = [_run(run, status)[1] for run in runs]
            samples: list[list[float]] = [[] for _ in runs]
            for repeat in range(args.repeat):
                for i in range(len(runs))[:: -1 if repeat % 2 else 1]:
                    elapsed, output = _run(runs[i], status)
                    assert output == outputs[i], f"unstable output in {name}"
                    samples[i].append(elapsed)
            for i, run in enumerate(runs):
                peak = None
                if sys.platform == "linux" and Path("/usr/bin/time").is_file():
                    # Measure peak memory outside the timed samples.
                    log = Path(directory) / "rss"
                    _, output = _run(
                        ["/usr/bin/time", "-q", "-o", str(log), "-f", "%M", *run],
                        status,
                    )
                    assert output == outputs[i]
                    peak = int(log.read_text())
                print(
                    json.dumps(
                        {
                            "case": name,
                            "version": versions[i],
                            "median_ms": round(statistics.median(samples[i]), 2),
                            "peak_rss_kib": peak,
                            "stdout_bytes": outputs[i][0],
                            "stdout_sha256": outputs[i][1],
                            "samples_ms": [round(t, 2) for t in samples[i]],
                        }
                    ),
                    flush=True,
                )


if __name__ == "__main__":
    main()
