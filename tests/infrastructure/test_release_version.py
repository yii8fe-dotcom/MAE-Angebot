"""The program knows which release it is and says so in the app and in diagnostics."""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.infrastructure import release
from scripts import build_windows


@pytest.fixture
def released(monkeypatch):
    monkeypatch.setitem(sys.modules, "app._release", SimpleNamespace(VERSION="v0.1.9"))
    release.release_version.cache_clear()
    yield
    release.release_version.cache_clear()


def test_source_checkout_reports_no_release(monkeypatch):
    monkeypatch.setitem(sys.modules, "app._release", None)  # import fails like a checkout
    release.release_version.cache_clear()
    try:
        assert release.release_version() is None
    finally:
        release.release_version.cache_clear()


def test_status_and_health_name_the_release(released, client):
    assert client.get("/api/desktop/status").json()["release"] == "v0.1.9"
    assert client.get("/api/health").json()["release"] == "v0.1.9"


def test_build_takes_the_release_tag(monkeypatch):
    monkeypatch.delenv("MAE_RELEASE_VERSION", raising=False)
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    monkeypatch.setenv("GITHUB_REF_NAME", "v0.1.9")
    assert build_windows.release_version() == "v0.1.9"
    monkeypatch.setenv("MAE_RELEASE_VERSION", "v0.2.0")
    assert build_windows.release_version() == "v0.2.0"
    monkeypatch.setenv("MAE_RELEASE_VERSION", "v1; rm -rf")
    with pytest.raises(ValueError):
        build_windows.release_version()


def test_local_build_is_marked_as_local(monkeypatch):
    for name in ("MAE_RELEASE_VERSION", "GITHUB_REF_TYPE", "GITHUB_REF_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(stdout="v0.1.8-3-gabc1234-dirty\n"),
    )
    assert build_windows.release_version() == "v0.1.8-3-gabc1234-dirty lokal"


def test_installer_shows_plain_versions_only():
    assert build_windows.installer_version("v0.1.9", "0.1.0") == "0.1.9"
    assert build_windows.installer_version("v0.1.8-3-gabc lokal", "0.1.0") == "0.1.0"


def test_app_version_matches_pyproject():
    """The code keeps its own copy of the version; it must not drift from the project's."""
    import tomllib

    from tests import ROOT

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert release.APP_VERSION == project["project"]["version"]
