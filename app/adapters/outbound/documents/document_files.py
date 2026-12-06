"""Size limit and safe display names of uploaded files, shared by every reader."""

from pathlib import Path

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_NAME_LENGTH = 180


def clean_name(name: str) -> str:
    base = Path(name.replace("\\", "/")).name or "Dokument"
    if len(base) <= MAX_NAME_LENGTH:
        return base
    # Shorten the stem, never the file type: readers and resume logic depend on it.
    suffix = Path(base).suffix
    if not suffix or len(suffix) > 16:
        return base[:MAX_NAME_LENGTH]
    return base[: MAX_NAME_LENGTH - len(suffix)] + suffix
