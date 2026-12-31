#!/usr/bin/env bash
# Cross-compile the exact regex version used by the CLI for Pyodide.
set -euo pipefail
export SOURCE_DATE_EPOCH=1767225600
export PYODIDE_XBUILDENV_PATH="${PYODIDE_XBUILDENV_PATH:-${RUNNER_TEMP:-$PWD/build}/pyodide-xbuildenv}"
output="${1:-build/wasm}"
mkdir -p "$output"
build=(
  uv run --no-project --python 3.14
  --with 'pyodide-build[resolve]==0.39.4'
  --with setuptools==84.2.1 --with wheel==0.48.0
  --with trove-classifiers==2026.9.21.13 pyodide
)
"${build[@]}" xbuildenv install 314.0.8
"${build[@]}" build --no-isolation 'regex==2026.12.32' -o "$output"
(
  cd "$output"
  echo 'e0a7a5bdbde090b9a59c678e5820b31ebbd39868c896dd6c64ca834e67f70f4c  regex-2026.12.32-cp314-cp314-pyemscripten_2026_0_wasm32.whl' | sha256sum --check -
)
