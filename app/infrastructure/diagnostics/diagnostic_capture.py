"""Opt-in, bounded local DPAPI storage. Ciphertext never enters support exports."""

# A diagnostic write must never replace the processing failure.
# ruff: noqa: BLE001
import asyncio
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from uuid import UUID, uuid4

from app.infrastructure.dpapi import protect

CAPTURE_ENV = "MAE_DIAGNOSTICS_CAPTURE_INVALID_RESPONSES"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_STORAGE_BYTES = 8 * 1024 * 1024
MAX_CAPTURES = 4
MAX_AGE_SECONDS = 7 * 24 * 3600
WRITE_TIMEOUT_SECONDS = 5
_writer = threading.Lock()
_pending_write = None
_STAGES = {"schema", "json", "completeness", "output_budget", "semantic"}


class CaptureUnavailable(ValueError):
    def __init__(self):
        super().__init__("capture_missing_or_expired")
        self.code = "capture_missing_or_expired"


def _directory(directory):
    base = Path(directory).resolve()
    target = base / "diagnostic-captures"
    if target.is_symlink() or target.is_junction() or not target.resolve().is_relative_to(base):
        raise ValueError("capture_directory_invalid")
    return target


def _owned(path):
    if path.suffix != ".dpapi" or path.is_symlink() or path.is_junction():
        return False
    try:
        return str(UUID(path.stem)) == path.stem
    except ValueError:
        return False


def _inventory(directory):
    """Only our opaque capture filenames are eligible for seven-day expiry."""
    current, files = time.time(), []
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= 64:
                raise ValueError("capture_directory_limit")
            path = Path(entry.path)
            owned_temp = bool(re.fullmatch(r"\.capture-[a-z0-9_]{8}\.tmp", path.name))
            if (
                not (_owned(path) or owned_temp)
                or path.is_symlink()
                or path.is_junction()
                or not entry.is_file(follow_symlinks=False)
            ):
                continue
            stat = entry.stat(follow_symlinks=False)
            if current - stat.st_mtime > MAX_AGE_SECONDS:
                path.unlink()
            else:
                files.append((path, stat.st_mtime, stat.st_size))
    return sorted(files, key=lambda item: (item[1], item[0].name))


def _save_locked(directory, project_id, job, response, stage):
    try:
        destination = _directory(directory)
        destination.mkdir(parents=True, exist_ok=True)
        files = _inventory(destination)
        envelope = {
            "schema_version": 1,
            "project_id": project_id,
            "job_id": job.id,
            "job_attempt": job.attempts,
            "prompt_sha256": job.prompt_sha256,
            "created_at": time.time(),
            "failure_stage": stage,
            "usage": {
                "response_tokens": job.response_tokens,
                "provider_output_incomplete": job.provider_output_incomplete,
            },
            "response": response,
        }
        encrypted = protect(json.dumps(envelope, ensure_ascii=False).encode("utf-8"))
        if len(encrypted) > MAX_RESPONSE_BYTES:
            return {"status": "omitted", "reason": "capture_storage_limit"}
        size = sum(item[2] for item in files)
        while files and (len(files) >= MAX_CAPTURES or size + len(encrypted) > MAX_STORAGE_BYTES):
            oldest, _, amount = files.pop(0)
            oldest.unlink()
            size -= amount
        capture_id = str(uuid4())
        fd, temporary = tempfile.mkstemp(prefix=".capture-", suffix=".tmp", dir=destination)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination / (capture_id + ".dpapi"))
        finally:
            Path(temporary).unlink(missing_ok=True)
        return {
            "status": "captured",
            "capture_id": capture_id,
            "response_bytes": len(response.encode("utf-8")),
        }
    except Exception:
        return {"status": "omitted", "reason": "capture_write_unavailable"}
    finally:
        _writer.release()


async def capture_invalid_response(
    directory, project_id, job, response_text, *, failure_stage="schema"
):
    """Called only at a rejected-response boundary; never captures successful calls."""
    global _pending_write
    if os.environ.get(CAPTURE_ENV, "").casefold() not in {"1", "true", "yes"}:
        return {"status": "disabled"}
    if directory is None:
        return {"status": "omitted", "reason": "capture_directory_unavailable"}
    if failure_stage not in _STAGES or type(response_text) is not str:
        return {"status": "omitted", "reason": "capture_input_unavailable"}
    try:
        oversized = (
            len(response_text) > MAX_RESPONSE_BYTES
            or len(response_text.encode("utf-8")) > MAX_RESPONSE_BYTES
        )
    except UnicodeError:
        return {"status": "omitted", "reason": "capture_input_unavailable"}
    if oversized:
        return {"status": "omitted", "reason": "response_size_limit"}
    if not _writer.acquire(blocking=False):
        return {"status": "omitted", "reason": "capture_writer_busy"}
    # A timed-out write retains the sole writer slot until the bounded worker exits;
    # a later failure cannot enqueue another plaintext response behind a stuck disk.
    loop = asyncio.get_running_loop()
    worker = loop.create_future()
    _pending_write = worker

    def finished(result):
        global _pending_write
        if not worker.done():
            worker.set_result(result)
        if _pending_write is worker:
            _pending_write = None

    def write():
        global _pending_write
        result = _save_locked(directory, project_id, job, response_text, failure_stage)
        try:
            loop.call_soon_threadsafe(finished, result)
        except RuntimeError:
            if _pending_write is worker:
                _pending_write = None

    # A single daemon owns at most one bounded response. Unlike the default
    # executor it cannot hold up asyncio.run() shutdown on an unresponsive disk.
    thread = threading.Thread(target=write, name="MAE diagnostic capture", daemon=True)
    try:
        thread.start()
    except Exception:
        _pending_write = None
        _writer.release()
        return {"status": "omitted", "reason": "capture_writer_unavailable"}
    try:
        return await asyncio.wait_for(asyncio.shield(worker), timeout=WRITE_TIMEOUT_SECONDS)
    except TimeoutError:
        return {"status": "omitted", "reason": "capture_write_deadline"}


def load_capture(directory, capture_id, project_id, job):
    if str(UUID(capture_id)) != capture_id:
        raise ValueError("capture_id_invalid")
    path = _directory(directory) / (capture_id + ".dpapi")
    if not _owned(path):
        raise ValueError("capture_path_invalid")
    try:
        stat = path.stat()
    except FileNotFoundError:
        raise CaptureUnavailable() from None
    if time.time() - stat.st_mtime > MAX_AGE_SECONDS:
        raise CaptureUnavailable()
    if stat.st_size > MAX_RESPONSE_BYTES:
        raise ValueError("capture_oversized")
    with path.open("rb") as stream:
        encrypted = stream.read(MAX_RESPONSE_BYTES + 1)
    if len(encrypted) > MAX_RESPONSE_BYTES:
        raise ValueError("capture_oversized")
    plain = protect(encrypted, decrypt=True)
    if len(plain) > MAX_RESPONSE_BYTES:
        raise ValueError("capture_oversized")
    value = json.loads(plain)
    if (
        value.get("schema_version") != 1
        or value.get("project_id") != project_id
        or value.get("job_id") != job.id
        or value.get("prompt_sha256") != job.prompt_sha256
        or type(value.get("response")) is not str
        or not isinstance(value.get("created_at"), (float, int))
        or not 0 <= time.time() - value["created_at"] <= MAX_AGE_SECONDS
    ):
        raise ValueError("capture_identity_or_age_mismatch")
    return value
