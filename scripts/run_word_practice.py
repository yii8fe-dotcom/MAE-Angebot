"""One real, isolated Word comparison through HTTP, Engine and native Copilot.

The frozen package and oracle are verified but never changed. Only its five Word
inputs and standard matrix are imported; expected results never reach the model.
"""

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import socket
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path


def utc():
    return datetime.now(UTC).isoformat()


def write(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_package(package):
    frozen = json.loads((package / "FREEZE.json").read_text(encoding="utf-8"))
    for name, digest in frozen["files"].items():
        path = (package / name).resolve()
        if not path.is_relative_to(package) or not path.is_file() or sha(path) != digest:
            raise ValueError(f"Frozen input package changed: {name}")
    return sha(package / "FREEZE.json")


def source_files(root):
    files = {}
    for directory in ("app", "config", "web"):
        for path in (root / directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                files[path.relative_to(root).as_posix()] = sha(path)
    return files


def configure(args, folder):
    sys.path.insert(0, str(args.source_root))
    os.environ.update(
        MAE_DATA_DIR=str(folder / "profile/data"),
        MAE_DIAGNOSTICS_CAPTURE_INVALID_RESPONSES="1",
        MAE_DIAGNOSTICS_RESOURCES="1",
        MAE_DIAGNOSTICS_RESOURCE_INTERVAL_SECONDS="5",
        MAE_DIAGNOSTICS_SDK_TRACE="1",
        MAE_DIAGNOSTICS_SDK_TRACE_SECONDS="86400",
        MAE_DIAGNOSTICS_SDK_TRACE_EVENTS="100000",
    )
    if args.env_file:
        from dotenv import dotenv_values

        values = dotenv_values(args.env_file)
        for key in ("COPILOT_GITHUB_TOKEN", "COPILOT_CLI_PATH"):
            if values.get(key):
                os.environ[key] = values[key]
    if not os.environ.get("COPILOT_GITHUB_TOKEN"):
        from app.desktop_settings import SettingsStore
        from app.paths import desktop_profile

        settings = SettingsStore(desktop_profile()).load()
        if settings.get("token"):
            os.environ["COPILOT_GITHUB_TOKEN"] = settings["token"]


async def main(args):
    args.package = args.package.resolve()
    args.source_root = args.source_root.resolve()
    folder = args.output.resolve()
    frozen_hash = verify_package(args.package)
    source_manifest = source_files(args.source_root)
    prior_receipt = None
    if args.resume_from:
        args.resume_from = args.resume_from.resolve()
        prior_receipt = json.loads((args.resume_from / "receipt.json").read_text(encoding="utf-8"))
        if prior_receipt.get("status") not in {
            "completed",
            "completed_with_warnings",
            "failed",
            "cancelled",
            "externally_stopped",
        }:
            raise ValueError("Only a finished, exported practice run can be resumed.")
        if prior_receipt.get("status") == "externally_stopped" and not (
            prior_receipt.get("ended_utc")
            and (args.resume_from / "final/project.json").is_file()
            and (args.resume_from / "final/diagnostics.json").is_file()
        ):
            raise ValueError("An externally stopped run needs its preserved checkpoint exports.")
        if prior_receipt["frozen_package_sha256"] != frozen_hash:
            raise ValueError("Resume package differs from the previous frozen package.")
    folder.mkdir(parents=True, exist_ok=False)
    if args.resume_from:
        shutil.copytree(args.resume_from / "profile/data", folder / "profile/data")
    configure(args, folder)
    import httpx
    import uvicorn

    from app.main import app

    conf = json.loads((args.package / "campaign.json").read_text(encoding="utf-8"))
    options = {
        **conf["start_options"],
        "model": args.model,
        "reasoning_effort": args.effort,
        "reader_model": args.model,
        "reader_reasoning_effort": args.effort,
        "mapping_model": args.model,
        "mapping_reasoning_effort": args.effort,
        "context_tier": args.context_tier,
        "reader_context_tier": args.context_tier,
        "mapping_context_tier": args.context_tier,
        "job_input_tokens": 250000,
        "output_tokens": None,
    }
    receipt = {
        "started_utc": utc(),
        "host_role": args.host_role,
        "host_hash": hashlib.sha256(platform.node().encode()).hexdigest(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "pid": os.getpid(),
        "settings_requested": options,
        "packages": {
            k: importlib.metadata.version(k)
            for k in ("github-copilot-sdk", "fastapi", "pydantic", "pypdfium2", "httpx")
        },
        "frozen_package_sha256": frozen_hash,
        "source_manifest": source_manifest,
        "runner_sha256": sha(Path(__file__)),
        "real_pipeline": True,
        "input_kind": "docx_only",
        "oracle_sent": False,
        "independent_execution_count": 0 if prior_receipt else 1,
        "fresh_project": prior_receipt is None,
        "resumed_from": {
            "project_id": prior_receipt["project_id"],
            "run_id": prior_receipt.get("run_id"),
            "source_manifest": prior_receipt["source_manifest"],
        }
        if prior_receipt
        else None,
        "automatic_resume": False,
    }
    write(folder / "receipt.json", receipt)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if serving.done():
            await serving
        await asyncio.sleep(0.1)
    project_id = None
    observed = set()

    def preserve_events(payload):
        with (folder / "observed-events.jsonl").open("a", encoding="utf-8") as log:
            for run in payload.get("runs", []):
                for event in run.get("events", []):
                    key = (event["execution_id"], event.get("event_seq"))
                    if key not in observed:
                        observed.add(key)
                        log.write(json.dumps(event, ensure_ascii=False) + "\n")

    def harvest_captures():
        from app.desktop_settings import protect

        for path in (folder / "profile/data/diagnostic-captures").glob("*.dpapi"):
            target = folder / "invalid-responses" / path.with_suffix(".json").name
            if target.exists():
                continue
            value = json.loads(protect(path.read_bytes(), decrypt=True))
            if value.get("project_id") == project_id:
                target.parent.mkdir(exist_ok=True)
                write(target, value)

    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", timeout=120, trust_env=False
    ) as client:

        async def api(method, path, **kwargs):
            response = await client.request(method, path, **kwargs)
            if response.is_error:
                write(
                    folder / "http-error.json",
                    {
                        "method": method,
                        "path": path,
                        "status": response.status_code,
                        "body": response.text[:4000],
                    },
                )
            response.raise_for_status()
            return response

        async def export(tag):
            target = folder / tag
            target.mkdir(exist_ok=True)
            for endpoint, name in (
                ("json", "project.json"),
                ("diagnostics", "diagnostics.json"),
                ("export", "evaluation.xlsx"),
                ("report", "evidence.xlsx"),
            ):
                try:
                    content = (await api("GET", f"/api/projects/{project_id}/{endpoint}")).content
                    (target / name).write_bytes(content)
                    if endpoint == "diagnostics":
                        preserve_events(json.loads(content))
                except (httpx.HTTPError, OSError, ValueError) as error:
                    write(
                        target / (name + ".error.json"),
                        {"type": type(error).__name__, "message": str(error)[:1200]},
                    )

        try:
            provider = (await api("POST", "/api/copilot/check")).json()
            write(folder / "provider.json", provider)
            choice = next((m for m in provider.get("models", []) if m["id"] == args.model), None)
            if (
                not provider.get("connected")
                or not choice
                or args.effort not in choice["supported_reasoning_efforts"]
            ):
                receipt.update(
                    status="blocked", reason="Requested model/effort unavailable; no fallback."
                )
                return
            receipt["provider_model_metadata"] = choice
            word_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

            def attachment(name):
                path = args.package / name
                return (path.name, path.read_bytes(), word_type)

            if prior_receipt:
                project_id = prior_receipt["project_id"]
                project = (await api("GET", f"/api/projects/{project_id}/json")).json()
                expected = {
                    Path(name).name: sha(args.package / name)
                    for name in [conf["reference"], *conf["reference_additions"], *conf["offers"]]
                }
                actual = {
                    d["name"]: d["sha256"]
                    for d in project["documents"]
                    if d["active"] and d["kind"] in {"reference", "offer"}
                }
                if actual != expected:
                    raise ValueError("Saved original documents differ from frozen Word inputs.")
                receipt["project_id"] = project_id
            else:
                files = [("reference", attachment(conf["reference"]))]
                files += [("offers", attachment(name)) for name in conf["offers"]]
                standard = (await api("GET", "/api/matrix/standard")).json()
                write(folder / "matrix-standard.json", standard)
                project = (
                    await api(
                        "POST",
                        "/api/projects/import",
                        data={
                            "name": "Praxistest Pipeline – " + args.effort,
                            "profile_id": conf["profile_id"],
                            "standard_revision": str(standard["revision"]),
                            "pdf_reader": conf["pdf_reader"],
                        },
                        files=files,
                    )
                ).json()
                project_id = project["id"]
                receipt["project_id"] = project_id
                for name in conf["reference_additions"]:
                    project = (
                        await api(
                            "POST",
                            f"/api/projects/{project_id}/documents",
                            data={"kind": "reference", "pdf_reader": conf["pdf_reader"]},
                            files={"file": attachment(name)},
                        )
                    ).json()
            write(folder / "project-before.json", project)
            if not prior_receipt and (project["analysis"]["jobs"] or project["results"]):
                raise ValueError("New project unexpectedly contains prior work.")
            receipt["initial_job_count"] = len(project["analysis"]["jobs"])
            receipt["fresh_job_count"] = None if prior_receipt else 0
            write(folder / "receipt.json", receipt)
            await api("POST", f"/api/projects/{project_id}/start", json=options)
            begin, last_diag = time.monotonic(), 0
            with (folder / "progress.jsonl").open("w", encoding="utf-8") as log:
                while True:
                    project = (await api("GET", f"/api/projects/{project_id}/json")).json()
                    write(folder / "project-latest.json", project)
                    harvest_captures()
                    run, analysis = project["run"], project["analysis"]
                    event = {
                        "utc": utc(),
                        "elapsed_seconds": round(time.monotonic() - begin, 3),
                        "run": run,
                        "jobs": dict(Counter(j["status"] for j in analysis["jobs"].values())),
                        "requirements": len(analysis["requirements"]),
                        "results": len(project["results"]),
                        "issues": dict(
                            Counter(i["status"] for i in analysis["processing_issues"].values())
                        ),
                    }
                    log.write(json.dumps(event, ensure_ascii=False) + "\n")
                    log.flush()
                    print(
                        json.dumps(
                            {k: v for k, v in event.items() if k != "run"}
                            | {"stage": run["stage"], "status": run["status"]}
                        ),
                        flush=True,
                    )
                    if time.monotonic() - last_diag >= 60:
                        payload = (
                            await api("GET", f"/api/projects/{project_id}/diagnostics")
                        ).json()
                        write(folder / "diagnostics-latest.json", payload)
                        preserve_events(payload)
                        last_diag = time.monotonic()
                    if run["status"] not in ("running", "paused"):
                        break
                    await asyncio.sleep(15)
            task = app.state.engine.tasks.get(project_id)
            if task:
                await task
            await export("final")
            harvest_captures()
            project = (await api("GET", f"/api/projects/{project_id}/json")).json()
            receipt.update(
                status=project["run"]["status"],
                run_id=project["run"]["id"],
                error=project["run"]["error"],
                seconds=round(time.monotonic() - begin, 3),
                run_effective=project["run"],
            )
            receipt["frozen_package_unchanged"] = verify_package(args.package) == frozen_hash
            receipt["source_unchanged"] = source_files(args.source_root) == source_manifest
        except Exception as error:
            receipt.update(
                status="harness_error", error_type=type(error).__name__, error=str(error)[:1500]
            )
            if project_id:
                try:
                    await api(
                        "POST", f"/api/projects/{project_id}/control", json={"action": "cancel"}
                    )
                except (httpx.HTTPError, OSError) as cancellation_error:
                    receipt["cancellation_error"] = type(cancellation_error).__name__
                await export("error-export")
            raise
        finally:
            receipt["ended_utc"] = utc()
            write(folder / "receipt.json", receipt)
            server.should_exit = True
            await serving
            print(
                json.dumps({"final_status": receipt.get("status"), "project_id": project_id}),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New directory; must not exist")
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--model", default="gpt-5.6-luna")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--context-tier", default="default")
    parser.add_argument("--host-role", choices=["development", "execution"], required=True)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument(
        "--resume-from",
        type=Path,
        help="Copy and resume a finished practice run; cache use is recorded",
    )
    asyncio.run(main(parser.parse_args()))
