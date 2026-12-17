"""Read each PDF page through the selected Copilot vision model."""

import asyncio
import base64
import hashlib
import io
import json
import sys
from contextlib import suppress

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.application.analysis.prompts.prompt_registry import (
    VISION_SYSTEM,
    WORD_IMAGE_SYSTEM,
    prompt_version,
)
from app.application.analysis.tasks.live_activity import live_call
from app.application.analysis.tasks.structured_tasks import _response_failure
from app.application.analysis.tasks.task_failures import (
    ProviderTaskError,
    TaskValidationError,
    provider_failure_reason,
    retry_delay,
    sdk_retry_budget_exhausted,
    transient_error,
)
from app.application.ports import document_reader, model_provider
from app.application.token_meter import usage_meter
from app.domain.model_policy import task_timeout
from app.domain.models import Section
from app.infrastructure.budgeting import MAX_CALL_INPUT_BYTES, BudgetExceededError
from app.infrastructure.diagnostics.diagnostics import (
    link_failure,
    operation,
    preserve_failure,
    record,
    record_failure,
)
from app.infrastructure.diagnostics.validation_details import attach_validation_details
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.response_validation import json_content, validation_feedback
from app.infrastructure.validation_feedback import invalid_field


class PageReading(BaseModel):
    model_config = ConfigDict(extra="forbid")
    markdown: str
    warnings: list[str]
    is_blank: bool


class WordImageReading(BaseModel):
    model_config = ConfigDict(extra="forbid")
    complete: bool = Field(
        description="All image regions inspected; unreadable details remain in uncertainties."
    )
    transcription: str
    description: str
    uncertainties: list[str]
    is_blank: bool


def word_image_fingerprint(document, image, model, options):
    return fingerprint(
        [
            document.sha256,
            document.importer_version,
            image.sha256,
            image.id,
            model,
            options,
            WORD_IMAGE_SYSTEM,
            prompt_version("word_image"),
            WordImageReading.model_json_schema(),
        ]
    )


async def read_word_image(client, document, image, model, root, **options):
    from PIL import Image

    binary = await asyncio.to_thread(document_reader().word_image_bytes, document, image, root)
    with Image.open(io.BytesIO(binary)) as source:
        stream = io.BytesIO()
        source.convert("RGBA").save(stream, format="PNG")
    png = stream.getvalue()
    if len(png) > 18 * 1024 * 1024:
        raise BudgetExceededError(
            "Das eingebettete Bild überschreitet 18 MB; keine automatische Verkleinerung."
        )
    prompt = "Read this entire embedded original image. " + image.id
    reading, receipt = await validated_visual(
        client,
        png,
        model,
        WORD_IMAGE_SYSTEM,
        prompt,
        WordImageReading,
        validate_word_reading,
        document_id=document.id,
        **options,
    )
    return reading, {
        **receipt,
        "model": model,
        **options,
        "prompt": prompt,
        "prompt_version": prompt_version("word_image"),
        "prompt_sha256": fingerprint([WORD_IMAGE_SYSTEM, prompt]),
        "schema_sha256": fingerprint(WordImageReading.model_json_schema()),
        "image_sha256": image.sha256,
        "transmitted_image_sha256": hashlib.sha256(png).hexdigest(),
        "document_sha256": document.sha256,
    }


def validate_word_reading(reading):
    if not reading.complete:
        raise invalid_field(
            "Alle Bildbereiche müssen geprüft sein; unlesbare Details bleiben als Unsicherheit erhalten.",
            "complete",
            model_reason="Inspect every image region; keep unreadable details as uncertainties.",
        )
    has_content = bool(reading.transcription.strip() or reading.description.strip())
    if reading.is_blank == has_content:
        raise invalid_field(
            "Leerstatus und erfasster Bildinhalt widersprechen sich.",
            "is_blank",
            model_reason="The blank flag contradicts the recorded image content.",
        )


def validate_page_reading(reading):
    if reading.is_blank == bool(reading.markdown.strip()):
        raise invalid_field(
            "Leerstatus und erfasster Seiteninhalt widersprechen sich.",
            "is_blank",
            model_reason="The blank flag contradicts the recorded page content.",
        )


def parse_page_reading(content):
    reading = PageReading.model_validate_json(json_content(content))
    validate_page_reading(reading)
    return reading


async def validated_visual(client, image, model, system, prompt, schema, validate, **options):
    """One complete correction using the same original image and selected model."""
    attempts = []
    current = (
        prompt + "\nOutput schema: " + json.dumps(schema.model_json_schema(), ensure_ascii=False)
    )
    for attempt in range(2):
        if len((system + current).encode("utf-8")) > MAX_CALL_INPUT_BYTES:
            overflow = BudgetExceededError(
                "Der vollständige Textauftrag für das Bild überschreitet das Eingabebudget."
            )
            overflow.reading_attempts = attempts
            raise overflow
        try:
            content = await read_visual(client, image, model, system, current, **options)
        except ProviderTaskError as error:
            error.reading_attempts = attempts + [
                {
                    "attempt": attempt + 1,
                    "prompt": current,
                    "provider_failure_reason": error.provider_failure_reason,
                    "provider_attempts": getattr(error, "response_attempts", 0),
                }
            ]
            error.response_attempts = getattr(error, "response_attempts", 0) + len(attempts)
            raise
        try:
            reading = schema.model_validate_json(json_content(content))
            validate(reading)
        except (ValidationError, ValueError) as error:
            feedback = (
                validation_feedback(error)
                if isinstance(error, ValidationError)
                else error.validation_feedback
            )
            attempts.append({"attempt": attempt + 1, "prompt": current, "feedback": feedback})
            attach_validation_details(error, schema)
            record(
                "vision.validation_rejected",
                error=error,
                retry_attempt=attempt + 1,
            )
            if attempt:
                rejected = _response_failure(
                    TaskValidationError("Die Bildantwort blieb nach Korrektur ungültig."),
                    "schema_invalid",
                )
                rejected.validation_feedback = feedback
                rejected.response_attempts = len(attempts)
                rejected.reading_attempts = attempts
                raise rejected from None
            instruction = (
                prompt
                + "\nCorrect the complete JSON response using the same original image. "
                + "Address each reported field and validation reason. "
            )
            repair = {"output_schema": schema.model_json_schema(), "errors": feedback}
            current = instruction + json.dumps(
                {**repair, "rejected_answer": content}, ensure_ascii=False
            )
            if len((system + current).encode("utf-8")) > MAX_CALL_INPUT_BYTES:
                current = instruction + json.dumps(repair, ensure_ascii=False)
        else:
            attempts.append({"attempt": attempt + 1, "prompt": current, "feedback": []})
            return reading, {"attempts": attempts}


async def read_page(
    client,
    document,
    page_number,
    model,
    root=None,
    *,
    reasoning_effort=None,
    context_tier="default",
):
    with operation("pdf.render", document_id=document.id, page_number=page_number):
        if root is None:
            root = document_reader().data_root()
        image_path = await asyncio.to_thread(
            document_reader().render_page, document, page_number, root
        )
        image_bytes = await asyncio.to_thread(image_path.read_bytes)
    if len(image_bytes) > 18 * 1024 * 1024:
        raise BudgetExceededError(
            "Das Seitenbild ist bei 200 dpi größer als 18 MB. Die Seite wird nicht stillschweigend verkleinert."
        )
    prompt = (
        f"Read page {page_number} of {document.page_count} fully and visually. "
        "Preserve tables, footnotes and technical information shown graphically."
    )
    reading, receipt = await validated_visual(
        client,
        image_bytes,
        model,
        VISION_SYSTEM,
        prompt,
        PageReading,
        validate_page_reading,
        document_id=document.id,
        page_number=page_number,
        reasoning_effort=reasoning_effort,
        context_tier=context_tier,
    )
    return Section(
        id=f"p{page_number}",
        label=f"Seite {page_number}",
        text=reading.markdown
        if not reading.is_blank
        else "[Visuell als inhaltlich leere Seite erkannt.]",
        page_number=page_number,
        reading_attempts=receipt["attempts"],
        reader_metadata={
            "model": model,
            "reasoning_effort": reasoning_effort,
            "context_tier": context_tier,
            "prompt_version": prompt_version("vision"),
            "prompt_sha256": fingerprint([VISION_SYSTEM, prompt]),
            "output_schema_sha256": fingerprint(PageReading.model_json_schema()),
            "image_sha256": hashlib.sha256(image_bytes).hexdigest(),
            "document_sha256": document.sha256,
            "page_number": page_number,
        },
    ), reading.warnings


async def read_visual(client, image_bytes, model, system, prompt, **options):
    """Use the same bounded provider retry policy as structured text calls."""
    # Validation retries call this from inside their own `except` blocks.
    ambient = sys.exception()
    for attempt in range(3):
        try:
            return await _read_visual_once(client, image_bytes, model, system, prompt, **options)
        except Exception as error:  # noqa: BLE001 -- sanitize SDK failures at this boundary
            if attempt == 2 or not transient_error(error, ambient=ambient):
                from app.application.ports import model_provider

                reason = provider_failure_reason(error, ambient=ambient)
                exhaustion = (
                    "sdk_reported_exhausted"
                    if sdk_retry_budget_exhausted(error)
                    else "application_attempt_limit"
                    if attempt == 2
                    else "not_observed"
                )
                failure = ProviderTaskError(
                    model_provider().friendly_error(error),
                    recoverable_for_item=True,
                    provider_failure_reason=reason,
                    retry_exhaustion=exhaustion,
                )
                failure.response_attempts = attempt + 1
                record(
                    "provider.failure_scope",
                    provider_error_category=reason,
                    disposition="recoverable_item" if failure.recoverable_for_item else "fatal_run",
                    retry_source=exhaustion,
                )
                raise link_failure(failure, error) from None
            delay = retry_delay(error, attempt)
            record("retry.scheduled", retry_attempt=attempt + 1, delay_seconds=delay)
            await asyncio.sleep(delay)


async def _read_visual_once(
    client,
    image_bytes,
    model,
    system,
    prompt,
    *,
    document_id,
    page_number=None,
    reasoning_effort=None,
    context_tier="default",
):
    from copilot.generated.rpc import PermissionDecisionReject

    session = None
    pending_error = None
    provider_pending = True
    meter = usage_meter("reading", "vision" if system == VISION_SYSTEM else "word_image")
    timeout = task_timeout(reasoning_effort, vision=True, task="document_reading")
    with (
        operation(
            "vision.call",
            document_id=document_id,
            page_number=page_number,
            model=model,
            reasoning_effort=reasoning_effort,
            context_tier=context_tier,
            timeout_seconds=timeout,
            input_bytes=len((system + prompt).encode("utf-8")),
            image_bytes=len(image_bytes),
        ) as call,
        live_call(
            "vision" if system == VISION_SYSTEM else "word_image",
            {"document_id": document_id, "page_number": page_number},
            input_bytes=len(image_bytes) + len((system + prompt).encode("utf-8")),
        ) as live,
    ):

        def on_event(event):
            call.on_sdk_event(event)
            live.on_sdk_event(event)
            meter(event)

        try:
            with operation("session.create"):
                session = await client.create_session(
                    model=model,
                    **model_provider().session_transport_options(client, model),
                    reasoning_effort=reasoning_effort,
                    context_tier=context_tier,
                    available_tools=[],
                    tools=[],
                    mcp_servers={},
                    system_message={"mode": "replace", "content": system},
                    on_permission_request=lambda *_: PermissionDecisionReject(
                        feedback="MAE permits no tool execution."
                    ),
                    infinite_sessions={"enabled": False},
                    enable_config_discovery=False,
                    skip_custom_instructions=True,
                    enable_session_telemetry=False,
                    enable_session_store=False,
                    enable_skills=False,
                    enable_file_hooks=False,
                    enable_host_git_operations=False,
                    # Deltas only feed the live view; the answer is the final message.
                    streaming=True,
                    on_event=on_event,
                )
            with operation("send_and_wait", timeout_seconds=timeout):
                answer = await session.send_and_wait(
                    prompt,
                    attachments=[
                        {
                            "type": "blob",
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                            "mimeType": "image/png",
                            "displayName": f"Originalbild {page_number or document_id}",
                        }
                    ],
                    timeout=timeout,
                )
            provider_pending = False
            content = getattr(getattr(answer, "data", None), "content", None)
            content = content if isinstance(content, str) else ""
            live.answer(content)
            return content
        except BaseException as error:
            pending_error = error
            if provider_pending and not isinstance(error, asyncio.CancelledError):
                record_failure(error, failure_origin="provider")
            record("vision.error", error=error)
            if session:
                with (
                    suppress(Exception),
                    operation("session.abort", timeout_seconds=5),
                    preserve_failure(error),
                ):
                    await asyncio.wait_for(session.abort(), 5)
            raise
        finally:
            if session:
                with (
                    suppress(Exception),
                    operation("session.disconnect", timeout_seconds=5),
                    preserve_failure(pending_error),
                ):
                    await asyncio.wait_for(session.disconnect(), 5)
