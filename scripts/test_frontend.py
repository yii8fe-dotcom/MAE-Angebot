"""Run the existing frontend assertions in an isolated native browser, without Node.js."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from html import escape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_frontend import archive_for, native_platform, unpack


class TestResultParser(HTMLParser):
    __test__ = False

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = False
        self.matches = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "pre" and dict(attrs).get("id") == "mae-test-result":
            self.active = True
            self.matches += 1

    def handle_endtag(self, tag):
        if tag == "pre":
            self.active = False

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)


def parse_result(dom: str, expected_count: int) -> dict:
    parser = TestResultParser()
    parser.feed(dom)
    if parser.matches != 1:
        raise ValueError("Browser did not return exactly one completed test report.")
    result = json.loads("".join(parser.parts))
    tests = result.get("tests", [])
    if (
        result.get("complete") is not True
        or expected_count < 1
        or len(tests) != expected_count
        or result.get("passed") != sum(t.get("status") == "passed" for t in tests)
        or result.get("failed") != sum(t.get("status") == "failed" for t in tests)
        or result["passed"] + result["failed"] != expected_count
    ):
        raise ValueError("Browser test report is incomplete or inconsistent.")
    if result["failed"]:
        failures = [
            f"{test['name']}: {test.get('error', 'failed')}"
            for test in tests
            if test["status"] == "failed"
        ]
        raise ValueError("Browser assertions failed:\n" + "\n".join(failures))
    return result


def browser_executable(explicit: Path | None = None) -> Path:
    if explicit:
        if not explicit.is_file():
            raise ValueError(f"Browser executable not found: {explicit}")
        return explicit.resolve()
    candidates = []
    for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        if os.environ.get(variable):
            base = Path(os.environ[variable])
            candidates.extend(
                [
                    base / "Microsoft/Edge/Application/msedge.exe",
                    base / "Google/Chrome/Application/chrome.exe",
                ]
            )
    candidates.extend(
        [
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ]
    )
    for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
        if found := shutil.which(name):
            candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise ValueError(
        "No native Edge/Chrome browser found. Supply --browser with its executable path."
    )


def run_browser_page(browser, target, work, environment, flags, expected_count):
    """Use real time and HTTP so IndexedDB transactions can complete across reloads."""
    completed = threading.Event()
    reports = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            name = {"/": "index.html", "/tests.js": "tests.js"}.get(self.path)
            if name is None:
                # Components may poll local APIs that the harness does not serve;
                # the page can already be gone when the 404 is written.
                with suppress(ConnectionError):
                    self.send_error(404)
                return
            data = (target / name).read_bytes()
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/html" if name.endswith("html") else "text/javascript"
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if self.path != "/__test-result" or not 0 < length <= 1_000_000:
                self.send_error(400)
                return
            reports.append(self.rfile.read(length).decode("utf-8"))
            self.send_response(204)
            self.end_headers()
            completed.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        process = None
        try:
            process = subprocess.Popen(
                [
                    str(browser),
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--disable-background-networking",
                    f"--user-data-dir={work / 'browser-profile'}",
                    f"http://127.0.0.1:{server.server_port}/",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=environment,
                creationflags=flags,
            )
            if not completed.wait(timeout=45):
                raise ValueError(
                    f"Browser returned no complete test report (exit={process.poll()})."
                )
            if len(reports) != 1:
                raise ValueError("Browser returned multiple test reports.")
            return parse_result(
                '<pre id="mae-test-result">' + escape(reports[0]) + "</pre>", expected_count
            )
        finally:
            if process and process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            server.shutdown()
            worker.join(timeout=5)


def run_tests(browser: Path | None = None) -> dict:
    browser = browser_executable(browser)
    target = ROOT / ".local/frontend-tests"
    target.mkdir(parents=True, exist_ok=True)
    cache = ROOT / ".local/frontend-build"
    cache.mkdir(parents=True, exist_ok=True)
    lock = json.loads((ROOT / "config/frontend-build.lock.json").read_text(encoding="utf-8"))
    native = lock["esbuild"]["platforms"][native_platform()]
    sources = ROOT / "frontend/src"
    test_sources = sorted(
        sources.rglob("*.test.*"), key=lambda p: p.relative_to(sources).as_posix()
    )
    expected_count = sum(
        len(re.findall(r"^test\(", source.read_text(encoding="utf-8"), re.MULTILINE))
        for source in test_sources
    )
    entry = target / "entry.js"

    def relative(path: Path) -> str:
        return Path(os.path.relpath(path, target)).as_posix()

    entry.write_text(
        "".join(f'import "{relative(source)}";\n' for source in test_sources)
        + f'import {{ finish }} from "{relative(sources / "browserTestHarness.test.ts")}";\n'
        + "void finish();\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment.pop("NODE_OPTIONS", None)
    environment.pop("NODE_PATH", None)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with tempfile.TemporaryDirectory(prefix="native-", dir=target) as temporary:
        work = Path(temporary)
        aliases = []
        for package in lock["packages"]:
            destination = work / "vendor" / package["name"]
            unpack(archive_for(package, cache), destination)
            aliases.append(f"--alias:{package['name']}={destination}")
        unpack(archive_for(native, cache), work / "tool")
        executable = (work / "tool" / native["executable"]).resolve()
        if not executable.is_relative_to((work / "tool").resolve()):
            raise ValueError("Native builder path leaves its package.")
        version = subprocess.run(
            [str(executable), "--version"],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
            creationflags=flags,
        ).stdout.strip()
        if version != lock["esbuild"]["version"]:
            raise ValueError("Native builder version does not match the lock.")
        subprocess.run(
            [
                str(executable),
                str(entry),
                "--bundle",
                "--platform=browser",
                "--format=iife",
                "--target=es2022",
                "--jsx=automatic",
                '--define:process.env.NODE_ENV="production"',
                f"--outfile={target / 'tests.js'}",
                *aliases,
            ],
            check=True,
            env=environment,
            creationflags=flags,
        )
        page = target / "index.html"
        page.write_text(
            '<!doctype html><html lang="en"><meta charset="utf-8"><title>MAE frontend tests</title><body><script src="tests.js"></script></body></html>',
            encoding="utf-8",
        )
        result = run_browser_page(browser, target, work, environment, flags, expected_count)
    (target / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", type=Path)
    args = parser.parse_args()
    try:
        result = run_tests(args.browser)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Frontend tests failed: {exc}\n")
    print(f"{result['passed']} frontend tests passed in a native browser; no Node.js used.")


if __name__ == "__main__":
    main()
