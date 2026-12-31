"""Exercise the built Pages artifact in Chromium, including the actual WASM."""

from __future__ import annotations

import argparse
import json
import mimetypes
from pathlib import Path

from playwright.sync_api import Page, Route, sync_playwright

from jsondiffview import compare

ORIGIN = "https://playground.test/jsondiffview/"


def exercise(page: Page) -> None:
    page.set_default_timeout(10_000)
    page.goto(ORIGIN)
    page.locator("#runtime.ready").wait_for(timeout=60_000)
    output = page.locator("#output")
    before = page.locator("#before")
    after = page.locator("#after")
    original = compare(before.input_value(), after.input_value())
    assert output.text_content() == original.render()

    # Include both native scrollbars. A paint layer with a larger viewport
    # would stop scrolling before the caret reaches the last character.
    before.fill(json.dumps(["abcdefgh" * 20] * 120, indent=2))
    before.evaluate(
        "e => { e.scrollTop = e.scrollHeight; e.scrollLeft = e.scrollWidth }"
    )
    page.locator("#counts strong").wait_for()
    positions = page.locator("#before-panel .editor").evaluate(
        "e => Array.from(e.children, el => [el.scrollTop, el.scrollLeft])"
    )
    lines, paint, caret = positions
    assert caret[0] > 0 and caret[1] > 0
    assert paint == caret and lines[0] == caret[0], positions
    page.locator("#restore").click()

    def tab(fmt: str) -> None:
        page.locator(f'[data-format="{fmt}"]').click()
        page.locator("#counts strong").wait_for()

    def download() -> str:
        with page.expect_download() as event:
            page.locator("#download-result").click()
        return event.value.path().read_text(encoding="utf-8")

    tab("paths")
    assert '~ "/services/1/port" -> "/services/0/port"' in output.inner_text()
    tab("stat")
    assert output.inner_text().startswith("5 changes")
    tab("json")
    assert download() == original.to_json()

    # Keep duplicate keys, very large integers and literal markup as input.
    before.fill('{"v":1,"v":2}')
    page.locator("#message").filter(has_text="duplicate").wait_for()
    old = r'{"v":90071992547409920,"msg":"<button>","d":1.00e0}'
    new = r'{"v":90071992547409921,"msg":"é 👩🏽‍💻","d":1.01e0}'
    before.fill(old)
    after.fill(new)
    page.locator("#before-panel .format").click()
    assert "90071992547409920" in before.input_value()
    output.filter(has_text="90071992547409921").wait_for()
    assert not page.locator("#workspace pre button").count()
    result = compare(old, new)
    assert download() == result.to_json()
    page.locator("#values").uncheck()
    page.locator("#counts strong").wait_for()
    assert download() == result.to_json(values=False)

    # A two-file open loads both inputs in order. Check the second page
    # through the same bytes that a user would save.
    many = json.dumps({str(i): i for i in range(55)})
    page.locator("#before-panel input[type=file]").set_input_files(
        [
            {"name": "a file.json", "mimeType": "application/json", "buffer": b"{}"},
            {"name": "b.json", "mimeType": "application/json", "buffer": many.encode()},
        ]
    )
    page.locator("#next").click()
    page.locator("#page").filter(has_text="51\u201355").wait_for()
    assert download() == compare("{}", many).to_json(values=False, offset=50)
    assert "'a file.json' b.json" in page.locator("#command").inner_text()
    page.locator("#restore").click()
    page.locator("#configure").click()
    page.locator("#ignore").fill("/services/*/port")
    page.locator("#apply").click()
    page.locator("#counts").filter(has_text="4 changes").wait_for()
    assert "9001" not in output.inner_text()

    # Verify that a narrow viewport does not lose access to either input.
    page.locator("#before-panel .expand").click()
    assert before.is_visible() and not after.is_visible()
    page.keyboard.press("Escape")
    assert after.is_visible()
    # At an odd tablet width the two editors share a fractional track.
    # Rounding the paint layer up to whole pixels makes the page scroll.
    page.set_viewport_size({"width": 1023, "height": 780})
    page.evaluate(
        "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    assert page.evaluate("document.documentElement.scrollWidth") <= 1023
    page.set_viewport_size({"width": 360, "height": 780})
    page.locator("#clear").click()
    before.fill('{"k":null}')
    page.locator('[data-panel="after-panel"]').click()
    after.fill('{"k":null}')
    page.locator("#compare").click()
    output.filter(has_text="No semantic differences.").wait_for()
    assert page.evaluate("document.documentElement.scrollWidth") <= 360


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path)
    parser.add_argument("--browser-path")
    args = parser.parse_args()
    requests: list[str] = []
    errors: list[str] = []

    def serve(route: Route) -> None:
        url = route.request.url
        name = url.removeprefix(ORIGIN) or "index.html"
        target = args.site / name
        if (
            not url.startswith(ORIGIN)
            or route.request.method != "GET"
            or not target.resolve().is_relative_to(args.site.resolve())
            or not target.is_file()
        ):
            errors.append(f"Unexpected request: {url}")
            route.abort()
            return
        requests.append(name)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        route.fulfill(path=target, content_type=mime)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=args.browser_path, ignore_default_args=["--hide-scrollbars"]
        )
        page = browser.new_page(viewport={"width": 1186, "height": 741})
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.context.route("**/*", serve)
        try:
            exercise(page)
        finally:
            browser.close()
    assert not errors, errors
    assert any(name.endswith(".wasm") for name in requests)
    print("Browser comparison, file inputs, pagination and responsive layout passed.")


if __name__ == "__main__":
    main()
