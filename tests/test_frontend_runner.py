import html
import json

import pytest

from scripts.test_frontend import parse_result


def page(result):
    return '<pre id="mae-test-result">' + html.escape(json.dumps(result)) + "</pre>"


def test_browser_runner_accepts_complete_passing_assertions():
    result = {
        "complete": True,
        "passed": 1,
        "failed": 0,
        "tests": [{"name": "assertion", "status": "passed"}],
    }
    assert parse_result(page(result), 1) == result


@pytest.mark.parametrize(
    "dom,count",
    [
        ("<html>script failed</html>", 1),
        (page({"complete": True, "passed": 0, "failed": 0, "tests": []}), 1),
        (
            page(
                {
                    "complete": True,
                    "passed": 1,
                    "failed": 0,
                    "tests": [{"name": "failure", "status": "failed"}],
                }
            ),
            1,
        ),
    ],
)
def test_browser_runner_never_accepts_missing_or_inconsistent_results(dom, count):
    with pytest.raises(ValueError):
        parse_result(dom, count)


def test_browser_runner_propagates_assertion_failure():
    result = {
        "complete": True,
        "passed": 0,
        "failed": 1,
        "tests": [{"name": "kept test", "status": "failed", "error": "Expected 1, received 0"}],
    }
    with pytest.raises(ValueError, match="kept test: Expected 1"):
        parse_result(page(result), 1)
