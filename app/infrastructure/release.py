"""Which version and which published release this program is.

APP_VERSION is the application version; pyproject.toml must name the same one
(a test checks it). The executable carries no pyproject.toml, so the code keeps
its own copy instead of reading the project metadata.

The Windows build writes ``app/_release.py`` from the release tag (for example
``v0.1.9``). A source checkout has no such file and reports no release.
"""

from functools import cache

APP_VERSION = "0.1.0"


@cache
def release_version():
    try:
        from app._release import VERSION
    except ImportError:
        return None
    return VERSION if isinstance(VERSION, str) and VERSION.strip() else None
