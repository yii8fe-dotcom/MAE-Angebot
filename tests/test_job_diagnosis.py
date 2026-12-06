import asyncio
import json
import os
import sqlite3
import sys
import threading
import time
import zlib
from uuid import uuid4

import pytest

from app.adapters.inbound.desktop import desktop, desktop_runtime
from app.application.analysis.prompts.prompt_registry import (
    SYSTEM,
    SYSTEM_POLICY_VERSION,
    prompt_version,
)
from app.application.analysis.retrieval import fingerprint
from app.application.analysis.tasks.structured_tasks import (
    TASK_VERSION,
    TaskBudget,
    job_key,
    make_prompt,
    prompt_schema,
)
from app.domain.evidence_models import CriteriaMappingResponse, EvidenceJob
from app.infrastructure.diagnostics import diagnostic_capture as captures
from app.support import job_diagnosis as diagnosis

PRIVATE = "PRIVATE_CUSTOMER_DOCUMENT_TOKEN_NEVER_EXPORT"


def fixture_job(kind="mapping"):
    data = {"requirements": [{"id": "r", "text": PRIVATE}], "criteria": [{"id": "allowed"}]}
    budget = TaskBudget(32000, 16000, 4096)
    prompt = make_prompt(kind, "Check original packet.", data, CriteriaMappingResponse, budget)
    options = {"reasoning_effort": "max", "context_tier": "default"}
    key = job_key(kind, "test-model", options, prompt, budget.strategy, budget.output_policy)
    return EvidenceJob(
        id=kind + ":" + key,
        kind=kind,
        status="failed",
        fingerprint=key,
        prompt=prompt,
        model="test-model",
        attempts=2,
        **options,
        task_version=prompt_version(kind),
        system_policy_version=SYSTEM_POLICY_VERSION,
        budget_strategy=budget.strategy,
        output_budget_policy=budget.output_policy,
        output_schema_hash=fingerprint(prompt_schema(CriteriaMappingResponse)),
        source_fingerprint=fingerprint(data),
        prompt_sha256=fingerprint([SYSTEM, prompt]),
    )


def database(tmp_path, job=None, *, embedded=False):
    profile = tmp_path / "profile"
    directory = profile / "data"
    directory.mkdir(parents=True)
    project_id, job = str(uuid4()), job or fixture_job()
    path = directory / "projects.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE projects(id TEXT PRIMARY KEY, payload TEXT)")
        connection.execute("CREATE TABLE evidence_jobs(project_id TEXT,id TEXT,payload TEXT)")
        if not embedded:
            connection.execute(
                "INSERT INTO evidence_jobs VALUES(?,?,?)",
                (project_id, job.id, job.model_dump_json()),
            )
        payload = {
            "id": project_id,
            "run": {"status": "running"},
            "analysis": {"jobs": {job.id: job.model_dump()} if embedded else {}},
        }
        connection.execute("INSERT INTO projects VALUES(?,?)", (project_id, json.dumps(payload)))
    return profile, project_id, job, path


@pytest.fixture
def fake_crypto(monkeypatch):
    monkeypatch.setenv(captures.CAPTURE_ENV, "1")
    monkeypatch.setattr(
        captures,
        "protect",
        lambda data, decrypt=False: (
            zlib.decompress(data[4:]) if decrypt else b"TEST" + zlib.compress(data)
        ),
    )


def test_inspect_reads_only_one_original_checkpoint(tmp_path, monkeypatch):
    profile, project_id, job, path = database(tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(
        desktop_runtime, "prepare", lambda *_: pytest.fail("offline action loaded credentials")
    )
    output = tmp_path / "inspect.json"
    assert diagnosis.run_job_diagnosis(profile, output, "inspect", project_id, job.id) == 0
    report = json.loads(output.read_text())
    assert report["checkpoint_writes"] is False
    assert report["job"]["original_attempts"] == 2
    assert PRIVATE not in output.read_text()
    assert path.read_bytes() == before


def test_windows_package_fixture_supports_offline_inspection_and_validation(tmp_path, fake_crypto):
    from scripts.test_windows_package import package_diagnosis_job

    profile, project_id, job, _ = database(tmp_path, package_diagnosis_job())
    result = tmp_path / "package.json"
    assert diagnosis.run_job_diagnosis(profile, result, "inspect", project_id, job.id) == 0
    assert json.loads(result.read_text())["contract"]["schema"] == "ReferenceResponse"
    capture = asyncio.run(
        captures.capture_invalid_response(
            profile / "data", project_id, job, '{"complete":', failure_stage="json"
        )
    )
    assert (
        diagnosis.run_job_diagnosis(
            profile, result, "validate", project_id, job.id, capture["capture_id"]
        )
        == 2
    )
    validation = json.loads(result.read_text())["validation"]
    assert validation["validation"]["details"][0]["rule"] == "json_invalid"


def test_inspect_ignores_jobs_embedded_in_project(tmp_path):
    profile, project_id, job, path = database(tmp_path, embedded=True)
    before = path.read_bytes()
    output = tmp_path / "inspect.json"
    assert diagnosis.run_job_diagnosis(profile, output, "inspect", project_id, job.id) == 2
    assert json.loads(output.read_text())["issue"] == "job_missing_or_oversized"
    assert path.read_bytes() == before


def test_inspect_rejects_previous_prompt_format(tmp_path):
    job = fixture_job()
    body = json.loads(job.prompt)
    body.update(
        task_version=job.task_version, output_schema=CriteriaMappingResponse.model_json_schema()
    )
    job.prompt = json.dumps(body)
    options = {"reasoning_effort": job.reasoning_effort, "context_tier": job.context_tier}
    job.fingerprint = fingerprint([TASK_VERSION, job.model, options, SYSTEM, job.prompt])
    job.id = f"{job.kind}:{job.fingerprint}"
    job.prompt_sha256 = fingerprint([SYSTEM, job.prompt])
    job.output_schema_hash = fingerprint(body["output_schema"])
    profile, project_id, job, path = database(tmp_path, job)
    before = path.read_bytes()
    output = tmp_path / "inspect.json"
    assert diagnosis.run_job_diagnosis(profile, output, "inspect", project_id, job.id) == 2
    assert json.loads(output.read_text())["issue"] == "unsupported_prompt_format"
    assert path.read_bytes() == before


def test_unknown_task_kind_has_explicit_reason(tmp_path):
    job = fixture_job("unrecognized_kind")
    profile, project_id, job, path = database(tmp_path, job)
    before = path.read_bytes()
    output = tmp_path / "unsupported.json"
    assert diagnosis.run_job_diagnosis(profile, output, "inspect", project_id, job.id) == 2
    assert json.loads(output.read_text())["issue"] == "job_kind_not_supported"
    assert path.read_bytes() == before


def test_capture_is_opt_in_encrypted_bounded_expiring_and_isolated(
    tmp_path, monkeypatch, fake_crypto
):
    job, project_id = fixture_job(), str(uuid4())
    monkeypatch.delenv(captures.CAPTURE_ENV)
    assert asyncio.run(captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE)) == {
        "status": "disabled"
    }
    assert not (tmp_path / "diagnostic-captures").exists()
    monkeypatch.setenv(captures.CAPTURE_ENV, "1")
    saved = []
    for _ in range(6):
        item = asyncio.run(captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE))
        assert item["status"] == "captured"
        saved.append(item)
    files = list((tmp_path / "diagnostic-captures").glob("*.dpapi"))
    assert len(files) == 4 and all(PRIVATE.encode() not in file.read_bytes() for file in files)
    assert not (files[0].parent / (saved[0]["capture_id"] + ".dpapi")).exists()
    assert not (files[0].parent / (saved[1]["capture_id"] + ".dpapi")).exists()
    assert all((files[0].parent / (item["capture_id"] + ".dpapi")).exists() for item in saved[-4:])
    loaded = captures.load_capture(tmp_path, saved[-1]["capture_id"], project_id, job)
    assert loaded["response"] == PRIVATE
    with pytest.raises(ValueError):
        captures.load_capture(tmp_path, saved[-1]["capture_id"], str(uuid4()), job)
    unrelated = files[0].parent / "user-file.txt"
    unrelated.write_text("preserve")
    old = files[0]
    os.utime(old, (time.time() - captures.MAX_AGE_SECONDS - 10,) * 2)
    assert (
        asyncio.run(captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE))["status"]
        == "captured"
    )
    assert not old.exists() and unrelated.read_text() == "preserve"
    assert not list(tmp_path.rglob("*.tmp"))


def test_capture_limits_and_crypto_failure_never_use_cleartext_fallback(
    tmp_path, monkeypatch, fake_crypto
):
    job, project_id = fixture_job(), str(uuid4())
    assert (
        asyncio.run(
            captures.capture_invalid_response(
                tmp_path, project_id, job, "x" * (captures.MAX_RESPONSE_BYTES + 1)
            )
        )["reason"]
        == "response_size_limit"
    )
    assert (
        asyncio.run(captures.capture_invalid_response(tmp_path, project_id, job, "\ud800"))[
            "reason"
        ]
        == "capture_input_unavailable"
    )
    captures._writer.acquire()
    try:
        assert (
            asyncio.run(captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE))[
                "reason"
            ]
            == "capture_writer_busy"
        )
    finally:
        captures._writer.release()

    def broken(*_, **__):
        raise ValueError(PRIVATE)

    monkeypatch.setattr(captures, "protect", broken)
    result = asyncio.run(captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE))
    assert result == {"status": "omitted", "reason": "capture_write_unavailable"}
    assert not list(tmp_path.rglob("*.dpapi"))


@pytest.mark.parametrize("cancel", [False, True])
def test_pending_capture_keeps_sole_writer_slot_until_worker_finishes(
    tmp_path, monkeypatch, fake_crypto, cancel
):
    entered, release = threading.Event(), threading.Event()
    original = captures._save_locked

    def blocked(*args):
        entered.set()
        release.wait(2)
        return original(*args)

    monkeypatch.setattr(captures, "_save_locked", blocked)
    monkeypatch.setattr(captures, "WRITE_TIMEOUT_SECONDS", 0.01 if not cancel else 5)

    async def scenario():
        job, project_id = fixture_job(), str(uuid4())
        pending = asyncio.create_task(
            captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE)
        )
        while not entered.is_set():
            await asyncio.sleep(0)
        if cancel:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            assert (await pending)["reason"] == "capture_write_deadline"
        worker = captures._pending_write
        assert worker is not None and not worker.done()
        assert (await captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE))[
            "reason"
        ] == "capture_writer_busy"
        release.set()
        assert (await worker)["status"] == "captured"
        await asyncio.sleep(0)
        assert captures._pending_write is None and not captures._writer.locked()

    asyncio.run(scenario())


def test_daemon_write_cannot_hold_up_asyncio_run_shutdown(tmp_path, monkeypatch, fake_crypto):
    entered, release = threading.Event(), threading.Event()
    original = captures._save_locked
    threads, factory = [], threading.Thread

    def thread(*args, **kwargs):
        value = factory(*args, **kwargs)
        threads.append(value)
        return value

    def blocked(*args):
        entered.set()
        release.wait(2)
        return original(*args)

    monkeypatch.setattr(captures.threading, "Thread", thread)
    monkeypatch.setattr(captures, "_save_locked", blocked)
    monkeypatch.setattr(captures, "WRITE_TIMEOUT_SECONDS", 0.01)
    try:
        started = time.monotonic()
        result = asyncio.run(
            captures.capture_invalid_response(tmp_path, str(uuid4()), fixture_job(), PRIVATE)
        )
        assert result["reason"] == "capture_write_deadline"
        assert time.monotonic() - started < 1
        assert entered.is_set() and threads[0].daemon and threads[0].is_alive()
    finally:
        release.set()
        for worker in threads:
            worker.join(2)
    assert not captures._writer.locked() and captures._pending_write is None


def test_ciphertext_orphans_share_rotation_size_and_expiry_limits(
    tmp_path, monkeypatch, fake_crypto
):
    directory = tmp_path / "diagnostic-captures"
    directory.mkdir()
    orphans = []
    for letter in "abcd":
        file = directory / (".capture-" + letter * 8 + ".tmp")
        file.write_bytes(b"x" * captures.MAX_RESPONSE_BYTES)
        orphans.append(file)
    foreign = directory / "user-owned.tmp"
    foreign.write_bytes(b"preserve")
    result = asyncio.run(
        captures.capture_invalid_response(tmp_path, str(uuid4()), fixture_job(), PRIVATE)
    )
    assert result["status"] == "captured"
    owned = captures._inventory(directory)
    assert len(owned) == 4 and sum(item[2] for item in owned) <= captures.MAX_STORAGE_BYTES
    assert sum(file.exists() for file in orphans) == 3 and foreign.read_bytes() == b"preserve"
    for path, _, _ in owned:
        os.utime(path, (time.time() - captures.MAX_AGE_SECONDS - 10,) * 2)
    assert captures._inventory(directory) == [] and foreign.exists()


def test_capture_thread_start_failure_releases_slot(tmp_path, monkeypatch, fake_crypto):
    class Thread:
        def __init__(self, **_):
            pass

        def start(self):
            raise RuntimeError(PRIVATE)

    monkeypatch.setattr(captures.threading, "Thread", Thread)
    result = asyncio.run(
        captures.capture_invalid_response(tmp_path, str(uuid4()), fixture_job(), PRIVATE)
    )
    assert result == {"status": "omitted", "reason": "capture_writer_unavailable"}
    assert captures._pending_write is None and not captures._writer.locked()


def test_capture_without_file_backed_store_has_no_fallback_directory(fake_crypto):
    result = asyncio.run(
        captures.capture_invalid_response(None, str(uuid4()), fixture_job(), PRIVATE)
    )
    assert result == {"status": "omitted", "reason": "capture_directory_unavailable"}
    assert not captures._writer.locked()


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI requires Windows")
def test_real_dpapi_roundtrip_contains_no_plaintext(tmp_path, monkeypatch):
    monkeypatch.setenv(captures.CAPTURE_ENV, "1")
    job, project_id = fixture_job(), str(uuid4())
    result = asyncio.run(captures.capture_invalid_response(tmp_path, project_id, job, PRIVATE))
    assert result["status"] == "captured"
    file = next(tmp_path.rglob("*.dpapi"))
    assert PRIVATE.encode() not in file.read_bytes()
    assert (
        captures.load_capture(tmp_path, result["capture_id"], project_id, job)["response"]
        == PRIVATE
    )


def test_offline_validation_preserves_safe_details_and_original_database(
    tmp_path, monkeypatch, fake_crypto
):
    profile, project_id, job, path = database(tmp_path)
    before = path.read_bytes()
    text = json.dumps(
        {
            "complete": True,
            "rows": "not an array",
            PRIVATE: PRIVATE,
        }
    )
    capture = asyncio.run(
        captures.capture_invalid_response(profile / "data", project_id, job, text)
    )
    monkeypatch.setattr(desktop_runtime, "prepare", lambda *_: pytest.fail("offline loaded login"))
    output = tmp_path / "validate.json"
    assert (
        diagnosis.run_job_diagnosis(
            profile, output, "validate", project_id, job.id, capture["capture_id"]
        )
        == 2
    )
    report = json.loads(output.read_text())
    assert report["validation"]["schema_validation"] == "failed"
    assert report["validation"]["validation"]["error_count"] == 2
    assert PRIVATE not in output.read_text()
    assert path.read_bytes() == before


def install_client(monkeypatch, response, calls, *, busy=False):
    from app.adapters.inbound.desktop import desktop_runtime
    from app.adapters.outbound.copilot import copilot_adapter, copilot_models
    from app.application.analysis.tasks import structured_tasks

    class Lock:
        def __init__(self, *_):
            pass

        def acquire(self):
            return not busy

        def close(self):
            calls.append("unlocked")

    class Client:
        async def stop(self):
            calls.append("stopped")

    async def started(*_):
        calls.append("started")

    async def models(*_):
        return {"test-model": object()}

    async def call(client, model, kind, payload, prompt, schema, **options):
        calls.append((prompt, payload, options))
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(desktop_runtime, "InstanceLock", Lock)
    monkeypatch.setattr(desktop_runtime, "prepare", lambda *_: calls.append("credentials"))
    monkeypatch.setattr(copilot_adapter, "new_client", Client)
    monkeypatch.setattr(copilot_adapter, "start_client", started)
    monkeypatch.setattr(copilot_models, "available_models", models)
    monkeypatch.setattr(copilot_models, "validate_options", lambda *_: None)
    monkeypatch.setattr(structured_tasks, "isolated_json_call", call)


@pytest.mark.parametrize(
    "response,status",
    [
        (
            json.dumps(
                {
                    "complete": True,
                    "rows": [
                        {
                            "id": "r",
                            "matches": [{"criterion_id": "allowed", "rationale": "Checked."}],
                        }
                    ],
                }
            ),
            "completed",
        ),
        (
            json.dumps(
                {
                    "complete": True,
                    "rows": [
                        {
                            "id": "r",
                            "matches": [{"criterion_id": "foreign", "rationale": "Checked."}],
                        }
                    ],
                }
            ),
            "validation_failed",
        ),
        (TimeoutError("request timed out " + PRIVATE), "failed"),
        (asyncio.CancelledError(PRIVATE), "failed"),
    ],
)
def test_one_live_call_uses_exact_original_prompt_and_never_writes_checkpoint(
    tmp_path, monkeypatch, response, status
):
    profile, project_id, job, path = database(tmp_path)
    before, calls = path.read_bytes(), []
    install_client(monkeypatch, response, calls)
    output = tmp_path / "replay.json"
    result = diagnosis.run_job_diagnosis(profile, output, "replay", project_id, job.id)
    report = json.loads(output.read_text())
    assert report["status"] == status
    assert result == (0 if status == "completed" else 2)
    actual = [entry for entry in calls if isinstance(entry, tuple)]
    assert len(actual) == 1 and actual[0][0] == job.prompt
    assert report["application_calls"] == 1 and "stopped" in calls and "unlocked" in calls
    assert PRIVATE not in output.read_text()
    assert path.read_bytes() == before
    jobs = report["diagnostics"]["runs"][0]["jobs"]
    assert jobs["complete"] is True
    assert jobs.get("unfinished_jobs", 0) == 0
    if isinstance(response, asyncio.CancelledError):
        assert jobs["cancelled_jobs"] == 1
    elif isinstance(response, Exception):
        assert jobs["other_failed_jobs"] == 1


def test_unknown_semantic_validator_is_never_reported_valid():
    job = fixture_job("test")
    body, model = diagnosis.job_contract(job)
    result = diagnosis.validate_response('{"complete":true,"rows":[]}', job, body, model)
    assert (
        result["schema_validation"] == "passed" and result["semantic_validation"] == "unavailable"
    )
    assert result["valid"] is False


@pytest.mark.parametrize("drift", ["prompt", "schema", "source", "system", "status", "task"])
def test_drift_or_nonfailed_job_refuses_network_and_preserves_checkpoint(
    tmp_path, monkeypatch, drift
):
    job = fixture_job()
    job = job.model_copy(
        update={
            "prompt": {
                "prompt": job.prompt + " ",
                "schema": job.prompt,
                "source": job.prompt,
                "system": job.prompt,
                "status": job.prompt,
                "task": job.prompt,
            }[drift],
            **({"output_schema_hash": "changed"} if drift == "schema" else {}),
            **({"source_fingerprint": "changed"} if drift == "source" else {}),
            **({"system_policy_version": "changed"} if drift == "system" else {}),
            **({"status": "completed"} if drift == "status" else {}),
            **({"task_version": "changed"} if drift == "task" else {}),
        }
    )
    profile, project_id, job, _path = database(tmp_path, job)
    calls = []
    install_client(monkeypatch, "unused", calls)
    output = tmp_path / "refused.json"
    assert diagnosis.run_job_diagnosis(profile, output, "replay", project_id, job.id) == 2
    assert calls == ["unlocked"]


@pytest.mark.parametrize(
    "change",
    [
        {"model": "changed-model"},
        {"reasoning_effort": "low"},
        {"context_tier": "long_context"},
        {"fingerprint": "0" * 64},
    ],
)
def test_saved_options_are_bound_to_original_job_identity(tmp_path, monkeypatch, change):
    job = fixture_job().model_copy(update=change)
    profile, project_id, job, path = database(tmp_path, job)
    before, calls = path.read_bytes(), []
    install_client(monkeypatch, "unused", calls)
    output = tmp_path / "options-drift.json"
    assert diagnosis.run_job_diagnosis(profile, output, "replay", project_id, job.id) == 2
    assert json.loads(output.read_text())["issue"] == "original_options_or_identity_drift"
    assert calls == ["unlocked"]
    assert path.read_bytes() == before


def test_profile_lock_and_output_guard_prevent_unsafe_actions(tmp_path, monkeypatch):
    profile, project_id, job, path = database(tmp_path)
    calls = []
    install_client(monkeypatch, "unused", calls, busy=True)
    output = tmp_path / "busy.json"
    assert diagnosis.run_job_diagnosis(profile, output, "replay", project_id, job.id) == 2
    assert json.loads(output.read_text())["issue"] == "desktop_profile_already_in_use"
    assert calls == []
    with pytest.raises(ValueError):
        diagnosis.run_job_diagnosis(profile, path, "inspect", project_id, job.id)


def test_cli_routes_one_job_and_requires_capture_only_for_offline_validate(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(diagnosis, "run_job_diagnosis", lambda *args: calls.append(args) or 0)
    arguments = [
        "MAE-Agent.exe",
        "--job-diagnosis",
        "replay",
        "--profile-dir",
        str(tmp_path),
        "--project-id",
        str(uuid4()),
        "--job-id",
        fixture_job().id,
        "--result",
        str(tmp_path / "result.json"),
    ]
    monkeypatch.setattr(sys, "argv", arguments)
    assert desktop.main() == 0 and calls[0][2] == "replay"
    monkeypatch.setattr(sys, "argv", ["MAE-Agent.exe", "--job-diagnosis", "validate"])
    with pytest.raises(SystemExit):
        desktop.main()
