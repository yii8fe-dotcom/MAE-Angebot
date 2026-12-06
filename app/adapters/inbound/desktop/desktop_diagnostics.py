"""Offline executable smoke test of real bundled libraries and resources."""

import asyncio
import hashlib
import io
import json
import os
import sys
import tempfile

from app.infrastructure.paths import resource_root


async def runtime_smoke(directory):
    from copilot import CopilotClient

    from app.adapters.outbound.copilot.copilot_adapter import native_runtime_connection, stop_client

    # No account, prompt, documents, model call or inherited login is used.
    for key in tuple(os.environ):
        if (key.startswith(("COPILOT_", "GITHUB_COPILOT_")) and "TOKEN" in key) or key in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
        ):
            os.environ.pop(key, None)
    client = CopilotClient(
        connection=native_runtime_connection(),
        mode="empty",
        use_logged_in_user=False,
        github_token="",
        base_directory=directory,
        working_directory=directory,
        log_level="none",
        enable_remote_sessions=False,
    )
    try:
        async with asyncio.timeout(30):
            await client.start()
            status = await client.get_status()
            return bool(status.version)
    finally:
        await stop_client(client)


def self_test():
    results = {}
    try:
        from app.adapters.inbound.desktop.frontend_assets import verify_bundle

        root = resource_root()
        verify_bundle(root, check_sources=False)
        results["frontend"] = True
        from app.adapters.outbound.persistence.matrix_standard import bundled_template

        standard = bundled_template()
        results["standard_matrix"] = bool(standard)
        from openpyxl import load_workbook

        from app.adapters.outbound.reporting.exports import catalog_workbook
        from app.application.workflow.demo import create_demo

        workbook = load_workbook(io.BytesIO(catalog_workbook(create_demo())))
        results["excel"] = bool(workbook.sheetnames)
        workbook.close()
        from app.adapters.outbound.documents.matrix_import import (
            REQUIRED_SHEETS,
            create_configuration,
        )
        from app.adapters.outbound.reporting.evaluation_export import evaluation_workbook

        project = create_demo()
        project.matrix = create_configuration(standard)
        workbook = load_workbook(io.BytesIO(evaluation_workbook(project)), read_only=True)
        results["evaluation_excel"] = workbook.sheetnames == list(REQUIRED_SHEETS)
        workbook.close()
        import pypdfium2 as pdfium
        from PIL import Image

        output = io.BytesIO()
        with Image.new("RGB", (240, 320), "white") as original:
            original.save(output, format="PDF")
        pdf = pdfium.PdfDocument(output.getvalue())
        try:
            page = pdf[0]
            bitmap = page.render(scale=1)
            rendered = bitmap.to_pil()
            results["pdf_render"] = len(pdf) == 1 and min(rendered.size) > 0
            rendered.close()
            bitmap.close()
            page.close()
        finally:
            pdf.close()
        import tkinter

        results["tkinter"] = bool(tkinter.Tcl().call("info", "patchlevel"))
        if getattr(sys, "frozen", False):
            runtime = root / "copilot-runtime"
            manifest = json.loads((root / "runtime-manifest.json").read_text(encoding="utf-8"))
            for name, digest in manifest["files"].items():
                path = (runtime / name).resolve()
                if not path.is_relative_to(runtime.resolve()):
                    raise ValueError("Invalid runtime manifest")
                with path.open("rb") as source:
                    if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                        raise ValueError("Runtime checksum mismatch")
            os.environ["COPILOT_CLI_PATH"] = str(runtime / "copilot-runtime.exe")
            os.environ["COPILOT_SKIP_CLI_DOWNLOAD"] = "1"
            from app.adapters.outbound.copilot.copilot_adapter import native_runtime_connection

            native_runtime_connection()
            results["native_copilot_runtime"] = True
            results["runtime_version"] = manifest["version"]
            with tempfile.TemporaryDirectory(prefix="MAE-Runtime-Check-") as directory:
                results["native_runtime_start_and_stop"] = asyncio.run(runtime_smoke(directory))
        return {
            "ok": all(value is True for key, value in results.items() if key != "runtime_version"),
            "frozen": bool(getattr(sys, "frozen", False)),
            "checks": results,
        }
    except Exception as exc:  # noqa: BLE001 — report any bundled-library failure without secret values
        # Only type and completed checks are recorded; provider secrets cannot leak.
        return {"ok": False, "error_type": type(exc).__name__, "checks": results}
