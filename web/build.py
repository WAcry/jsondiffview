"""Build the latest playground from a release wheel and a WebAssembly wheel."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import tarfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

from bridge import run

import jsondiffview

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PYODIDE = "314.0.8"
CORE_HASH = "ff3e5f9d9bc8e98ff30b99515535fc24d375994f47a978c61975d653e162ca37"
CORE_FILES = (
    "pyodide.mjs",
    "pyodide.asm.mjs",
    "pyodide.asm.wasm",
    "pyodide-lock.json",
    "python_stdlib.zip",
)
SAMPLES = {
    "deploy": "Service rollout",
    "custom-key": "Custom ID field",
    "strings": "Text and Unicode",
    "context": "Unchanged context",
    "matching": "Repeated values",
    "review": "Nested changes",
}


def fetch(url: str, digest: str) -> bytes:
    with urllib.request.urlopen(url, timeout=90) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected digest for {url}")
    return data


def runtime(dest: Path) -> None:
    url = (
        "https://github.com/pyodide/pyodide/releases/download/"
        f"{PYODIDE}/pyodide-core-{PYODIDE}.tar.bz2"
    )
    core = fetch(url, CORE_HASH)
    with tarfile.open(fileobj=io.BytesIO(core), mode="r:bz2") as archive:
        for name in CORE_FILES:
            stream = archive.extractfile(f"pyodide/{name}")
            if stream is None:
                raise ValueError(f"Missing runtime file {name}")
            (dest / name).write_bytes(stream.read())
    for project, tag, digest in (
        (
            "pyodide/pyodide",
            PYODIDE,
            "1f256ecad192880510e84ad60474eab7589218784b9a50bc7ceee34c2b91f1d5",
        ),
        (
            "python/cpython",
            "v3.14.2",
            "b0e25a78cffb43f4d92de8b61ccfa1f1f98ecbc22330b54b5251e7b6ba010231",
        ),
    ):
        license_text = fetch(
            f"https://raw.githubusercontent.com/{project}/{tag}/LICENSE", digest
        )
        (dest / f"{project.split('/')[1]}-license.txt").write_bytes(license_text)


def fonts(dest: Path) -> None:
    for family, weight, scope, digest in (
        (
            "mono",
            "400",
            "fontsource",
            "6c7b9eeb8258a803a86f0bd4edcd22c573cc6079aeaf2b8683c861d5740f64a4",
        ),
        (
            "sans",
            "wght",
            "fontsource-variable",
            "c99abce236f90b5d1a232c257bfedf6b31b06096ededc17b872961f9fd62ee3c",
        ),
    ):
        name = f"ibm-plex-{family}"
        url = f"https://registry.npmjs.org/@{scope}/{name}/-/{name}-6.0.2.tgz"
        with tarfile.open(fileobj=io.BytesIO(fetch(url, digest)), mode="r:gz") as pkg:
            for member, target in (
                (f"files/{name}-latin-{weight}-normal.woff2", f"{name}.woff2"),
                ("LICENSE", f"{name}-license.txt"),
            ):
                stream = pkg.extractfile(f"package/{member}")
                if stream is None:
                    raise ValueError(f"Missing {member} in {name}")
                (dest / target).write_bytes(stream.read())


def packages(dest: Path, wheel: Path, regex: Path) -> list[str]:
    with (ROOT / "uv.lock").open("rb") as file:
        locked = {pkg["name"]: pkg for pkg in tomllib.load(file)["package"]}
    version = locked["jsondiffview"]["version"]
    if (
        wheel.name != f"jsondiffview-{version}-py3-none-any.whl"
        or jsondiffview.__version__ != version
    ):
        raise ValueError("The playground and jsondiffview wheel must be in sync")
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if (
                name.startswith("jsondiffview/")
                and archive.read(name) != (ROOT / "src" / name).read_bytes()
            ):
                raise ValueError(f"Release and local sources differ for {name}")
    if not regex.name.startswith(f"regex-{locked['regex']['version']}-cp314-cp314-"):
        raise ValueError("Expected the locked regex version for WebAssembly")
    shutil.copy(wheel, dest)
    shutil.copy(regex, dest)
    # The web entry point uses the Python API, so it does not need Click.
    wcwidth = next(
        w for w in locked["wcwidth"]["wheels"] if w["url"].endswith("-none-any.whl")
    )
    wc_name = wcwidth["url"].rsplit("/", 1)[1]
    (dest / wc_name).write_bytes(
        fetch(wcwidth["url"], wcwidth["hash"].removeprefix("sha256:"))
    )
    return [wheel.name, regex.name, wc_name]


def examples() -> str:
    samples = []
    for stem, title in SAMPLES.items():
        pair = {
            side: (ROOT / "playground" / f"{stem}-{side}.json")
            .read_text(encoding="utf-8")
            .rstrip("\n")
            for side in ("before", "after")
        }
        options = {"keys": ["uuid"]} if stem == "custom-key" else {}
        samples.append({"title": title, "stem": stem, **pair, **options})
    # Show the real first review immediately, even on a cold WebAssembly load.
    preview = run(json.dumps(samples[0]))
    return (
        f"export const samples = {json.dumps(samples)}\n"
        f"export const preview = {preview}\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("regex", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=False)
    version = jsondiffview.__version__
    assets = output / f"v{version}"
    assets.mkdir()
    wheels = packages(assets, args.wheel, args.regex)
    runtime(assets)
    fonts(assets)
    html = (HERE / "index.html").read_text("utf-8").replace("@VERSION@", version)
    (output / "index.html").write_text(html, encoding="utf-8")
    for name in (
        "app.js",
        "code.js",
        "layout.js",
        "style.css",
        "logo.svg",
        "bridge.py",
    ):
        shutil.copy(HERE / name, assets)
    (assets / "examples.js").write_text(examples(), encoding="utf-8")
    worker = (HERE / "worker.js").read_text("utf-8")
    (assets / "worker.js").write_text(
        worker.replace('["@WHEELS@"]', json.dumps(wheels)), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
