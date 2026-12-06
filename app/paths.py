"""Separate immutable application resources from per-user desktop data."""

import os
import sys
from pathlib import Path


def resource_root() -> Path:
    # The checkout root lies one level above the app package, however deep this module sits.
    source = Path(__file__).resolve().parents[__name__.count(".")]
    return Path(getattr(sys, "_MEIPASS", source))


def desktop_profile() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    profile = base / "MAE-Agent"
    legacy = base / "MEA-Agent"
    # Keep existing projects, absolute document paths and DPAPI credentials together.
    return legacy if not profile.exists() and legacy.is_dir() else profile


def data_directory() -> Path:
    configured = os.environ.get("MAE_DATA_DIR") or os.environ.get("MEA_DATA_DIR")
    return Path(configured or resource_root() / ".local" / "data").resolve()
