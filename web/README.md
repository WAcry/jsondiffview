# Building the playground

The [playground](https://wacry.github.io/jsondiffview/) uses the latest
release wheel in a module worker. Pyodide, the two Python dependencies
needed by the API and the fonts are served from the same site. Editing
and comparison run in the tab. Inputs are neither sent to an API nor
written to browser storage by the app.

The **Playground** workflow runs on request from `main`. It checks the
latest GitHub Release against this checkout, builds the WebAssembly
dependency, runs the site in Chromium and deploys one Pages artifact.
It has no package publishing permissions. To test a candidate on Linux,
run these commands from the repository root with uv and Chrome installed.

```sh
uv build --wheel --no-sources
bash web/build-regex.sh
uv run --locked python web/build.py dist/*.whl build/wasm/*.whl build/site
uv run --locked --with playwright==1.66.1 python web/check.py build/site --browser-path "$(command -v google-chrome)"
```

Use a fresh output directory for each site build. Keep one project wheel
in `dist`. The first WebAssembly build downloads a cross-compiler. The
checked-in hash is for the pinned toolchain. When upgrading, update the
pins in `build-regex.sh` and `build.py` together and verify the new output.

Runtime and font sources are [Pyodide](https://github.com/pyodide/pyodide/tree/314.0.8),
[CPython](https://github.com/python/cpython/tree/v3.14.2) and
[IBM Plex](https://github.com/IBM/plex). Their license files are shipped
alongside the corresponding assets. Wheels include their own licenses.
