"""Which published release this program is.

The Windows build writes ``app/_release.py`` from the release tag (for example
``v0.1.9``). A source checkout has no such file and reports no release.
"""

from functools import cache


@cache
def release_version():
    try:
        from app._release import VERSION
    except ImportError:
        return None
    return VERSION if isinstance(VERSION, str) and VERSION.strip() else None
