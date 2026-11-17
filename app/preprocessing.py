from .copilot_models import session_options
from .diagnostics import operation, record
from .extractor_adapter import (
    canonical_read_complete,
    extract_document,
    replace_extractor_warnings,
    stored_extraction_current,
)
from .models import Section
from .pdf_assets import PageRenderError
from .processing_issues import issue_key, note_issue, resolve_issue
from .retrieval import fingerprint
from .structured_tasks import StructuredTaskRunner
from .vision_reader import read_page, read_word_image, word_image_fingerprint

VISION_WARNING = (
    "Mit GitHub Copilot visuell gelesen. Die Erfassung ist nicht als fehlerfrei qualifiziert; "
    "unsichere Angaben am Original prüfen."
)


def _page_order(section):
    return section.page_number or 0


async def prepare_word_images(project, document, client, guard):
    model = project.run.reader_model or project.run.model
    options = session_options(project.run, reader=True)
    for image in document.images:
        unit = f"{document.id}:{image.id}"
        if image.status == "unsupported":
            note_issue(
                project,
                "document_reading",
                unit,
                warning=True,
                document_id=document.id,
                reason="Dieses eingebettete Objekt kann nicht erfasst werden.",
            )
            continue
        identity = word_image_fingerprint(document, image, model, options)
        saved = {
            "complete": True,
            "transcription": image.transcription,
            "description": image.description,
            "uncertainties": image.uncertainties,
            "is_blank": image.is_blank,
        }
        if (
            image.status == "completed"
            and image.fingerprint == identity
            and image.metadata.get("output_sha256") == fingerprint(saved)
        ):
            continue
        document.read_complete = False
        guard.save()
        guard.check_pause()

        async def read_and_save(item):
            try:
                reading, metadata = await read_word_image(
                    client, document, item, model, guard.store.directory, **options
                )
            except (ValueError, TimeoutError) as error:
                item.metadata = {
                    "model": model,
                    **options,
                    "attempts": getattr(error, "reading_attempts", []),
                }
                guard.save()
                raise
            _save_word_reading(
                project,
                document,
                item,
                reading,
                metadata,
                model,
                options,
                word_image_fingerprint(document, item, model, options),
                guard,
            )

        await guard.collect(
            [image],
            read_and_save,
            phase="document_reading",
            key=lambda item: f"{document.id}:{item.id}",
            target=lambda item: {"document_id": document.id},
        )
    document.read_complete = not document.unprocessed_objects and all(
        i.status == "completed" for i in document.images
    )
    guard.save()
    if document.unprocessed_objects:
        note_issue(
            project,
            "document_reading",
            document.id,
            warning=True,
            document_id=document.id,
            reason="Nicht erfasste Word-Objekte sind in der Quellenansicht aufgeführt.",
        )
    elif document.read_complete:
        resolve_issue(project, "document_reading", document.id)
    guard.save()


def _save_word_reading(
    project, document, image, reading, metadata, model, options, identity, guard
):
    guard.assert_current()
    image.transcription = reading.transcription
    image.description = reading.description
    image.uncertainties = reading.uncertainties
    image.is_blank = reading.is_blank
    image.metadata = {**metadata, "output_sha256": fingerprint(reading.model_dump())}
    image.fingerprint = identity
    image.status = "completed"
    section = next(s for s in document.sections if s.id == image.section_id)
    section.text = reading.transcription
    section.reader_metadata.update(
        {
            "image_sha256": image.sha256,
            "model": model,
            "reading_fingerprint": identity,
            **options,
        }
    )
    # Descriptions are explicitly derived, never silently treated as transcription.
    section.blocks = [b for b in section.blocks if b.get("type") != "visual_reading"] + [
        {
            "type": "visual_reading",
            "description": reading.description,
            "uncertainties": reading.uncertainties,
            "is_blank": reading.is_blank,
            "transcription_is_model_generated": True,
        }
    ]
    description_id = image.section_id + "-description"
    document.sections = [s for s in document.sections if s.id != description_id]
    if reading.description.strip():
        description = Section(
            id=description_id,
            label=section.label + " · KI-Beschreibung",
            text=reading.description,
            kind="visual_description",
            parent_id=section.id,
            source_part=section.source_part,
            source_path=section.source_path + "#visual_description",
            related_ids=[section.id],
            reader_metadata={
                **section.reader_metadata,
                "source_type": "model_visual_description",
            },
        )
        document.sections.insert(document.sections.index(section) + 1, description)
    document.reader_model = model
    guard.save()


async def prepare_documents(project, client, store):
    guard = StructuredTaskRunner(project, client, store)
    project.run.stage = "reading"
    record("stage.changed", stage="reading")
    for document in project.documents:
        if not document.active:
            continue
        project.run.current_document = document.id
        if project.run.pause_requested:
            project.run.status = "paused"
            return False
        # The importer version identifies Word documents even when a long file name
        # was shortened before the ".docx" suffix was kept (older uploads).
        if document.importer_version or document.name.lower().endswith(".docx"):
            from .work_pool import PauseRequested

            try:
                await prepare_word_images(project, document, client, guard)
            except PauseRequested:
                project.run.status = "paused"
                guard.save()
                return False
            continue
        if document.read_complete:
            continue
        if document.reader == "pdf_extractor":
            # A stored canonical result for this exact PDF that covers every page is
            # final for capture; open review states stay warnings instead of
            # triggering a complete new (possibly different) extraction on each start.
            if not stored_extraction_current(document, store.directory):
                store.save(project)
                with operation("pdf.extractor", document_id=document.id, stage="reading"):
                    sections, warnings, provider = await extract_document(document, store.directory)
                guard.assert_current()
                document.sections = sections
                document.warnings = replace_extractor_warnings(document.warnings, warnings)
                document.reader_model = provider
            document.read_complete = canonical_read_complete(document.sections, document.page_count)
            if document.read_complete:
                resolve_issue(project, "document_reading", document.id)
            else:
                note_issue(
                    project,
                    "document_reading",
                    document.id,
                    warning=True,
                    document_id=document.id,
                    reason="Die PDF-Erfassung ist unvollständig; verfügbare Originalinhalte werden weiterverarbeitet. Fehlende Seiten und Klärpunkte stehen in den Dokumenthinweisen.",
                )
            guard.save()
            continue
        if document.page_count < 1:
            # Not a page document: an empty page range must never count as complete capture.
            continue
        done = {s.id for s in document.sections}
        render_failures = {}
        for number in range(1, document.page_count + 1):
            if f"p{number}" in done:
                continue
            if project.run.pause_requested:
                project.run.status = "paused"
                return False
            project.run.current_page = number
            store.save(project)

            async def read_and_save_page(page, document=document, render_failures=render_failures):
                try:
                    section, warnings = await read_page(
                        client,
                        document,
                        page,
                        project.run.reader_model or project.run.model,
                        store.directory,
                        **session_options(project.run, reader=True),
                    )
                except PageRenderError as error:
                    render_failures[page] = str(error)
                    raise
                guard.assert_current()
                # Pages read on a later start keep their original document position.
                document.sections = sorted([*document.sections, section], key=_page_order)
                prefix = f"Seite {page}: "
                document.warnings = [w for w in document.warnings if not w.startswith(prefix)] + [
                    prefix + w for w in warnings
                ]
                document.reader_model = project.run.reader_model or project.run.model
                guard.save()

            await guard.collect(
                [number],
                read_and_save_page,
                phase="document_reading",
                key=lambda page, document=document: f"{document.id}:p{page}",
                target=lambda page, document=document: {"document_id": document.id},
            )
            if number in render_failures:
                # The page stays an open point with its own code-owned reason.
                issue = project.analysis.processing_issues.get(
                    issue_key("document_reading", f"{document.id}:p{number}")
                )
                if issue:
                    issue.reason = render_failures[number]
                    guard.save()
        document.read_complete = {s.id for s in document.sections} >= {
            f"p{n}" for n in range(1, document.page_count + 1)
        }
        if VISION_WARNING not in document.warnings:
            document.warnings.append(VISION_WARNING)
        store.save(project)
    project.run.stage = "document_structuring"
    record("stage.changed", stage="document_structuring")
    project.run.current_document = None
    project.run.current_page = None
    return True
