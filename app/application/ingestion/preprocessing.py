from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.ingestion.vision_reader import (
    read_page,
    read_word_image,
    word_image_fingerprint,
)
from app.application.ports import document_reader
from app.domain.model_policy import session_options
from app.domain.models import Section
from app.domain.pdf_extraction import canonical_read_complete, replace_extractor_warnings
from app.domain.processing_issues import deferred_unit, note_issue, resolve_issue
from app.infrastructure.diagnostics.diagnostics import operation, record
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.work_pool import PauseRequested

VISION_CONCURRENCY = 4


def _page_order(section):
    return section.page_number or 0


async def prepare_word_images(project, document, client, guard):
    model = project.run.reader_model or project.run.model
    options = session_options(project.run, reader=True)
    pending = []
    unsupported = len(document.unprocessed_objects)
    for image in document.images:
        if image.status == "unsupported":
            unsupported += 1
            resolve_issue(project, "document_reading", f"{document.id}:{image.id}")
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
        image.status = "pending"
        if not deferred_unit("document_reading", f"{document.id}:{image.id}"):
            pending.append((image, identity))

    async def read_and_save(entry):
        item, identity = entry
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
            identity,
            guard,
        )
        guard.provider_successes += 1

    if pending:
        document.read_complete = False
        guard.save()
        await guard.collect(
            pending,
            read_and_save,
            phase="document_reading",
            limit=VISION_CONCURRENCY,
            key=lambda entry: f"{document.id}:{entry[0].id}",
            target=lambda item: {"document_id": document.id},
        )
    document.read_complete = not unsupported and all(
        i.status == "completed" for i in document.images
    )
    if unsupported:
        note_issue(
            project,
            "document_reading",
            document.id,
            warning=True,
            document_id=document.id,
            reason=f"Nicht unterstützte eingebettete Objekte in diesem Dokument: {unsupported}.",
        )
    else:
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


async def _read_pdf_pages(project, document, client, guard):
    done = {s.id for s in document.sections}
    pending = [
        n
        for n in range(1, document.page_count + 1)
        if f"p{n}" not in done and not deferred_unit("document_reading", f"{document.id}:p{n}")
    ]
    model = project.run.reader_model or project.run.model
    options = session_options(project.run, reader=True)

    async def read_and_save_page(page):
        project.run.current_page = page
        guard.save()
        section, warnings = await read_page(
            client, document, page, model, guard.store.directory, **options
        )
        guard.assert_current()
        # Pages read on a later start keep their original document position.
        document.sections = sorted([*document.sections, section], key=_page_order)
        prefix = f"Seite {page}: "
        document.warnings = [w for w in document.warnings if not w.startswith(prefix)] + [
            prefix + w for w in warnings
        ]
        document.reader_model = model
        guard.save()
        guard.provider_successes += 1

    await guard.collect(
        pending,
        read_and_save_page,
        phase="document_reading",
        limit=VISION_CONCURRENCY,
        key=lambda page: f"{document.id}:p{page}",
        target=lambda page: {"document_id": document.id},
    )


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
            if deferred_unit("document_reading", document.id):
                continue
            # A stored canonical result for this exact PDF that covers every page is
            # final for capture; open review states stay warnings instead of
            # triggering a complete new (possibly different) extraction on each start.
            if not document_reader().stored_extraction_current(document, store.directory):
                store.save(project)
                with operation("pdf.extractor", document_id=document.id, stage="reading"):
                    sections, warnings, provider = await document_reader().extract_document(
                        document, store.directory
                    )
                guard.assert_current()
                document.sections = sections
                document.warnings = replace_extractor_warnings(document.warnings, warnings)
                document.reader_model = provider
            document.read_complete = canonical_read_complete(document.sections, document.page_count)
            unfinished = set(range(1, document.page_count + 1)) - {
                s.page_number
                for s in document.sections
                if s.reader_metadata.get("extraction_completed") == 1
            }
            if not unfinished:
                resolve_issue(project, "document_reading", document.id)
            else:
                note_issue(
                    project,
                    "document_reading",
                    document.id,
                    blocked=True,
                    document_id=document.id,
                    reason="PDF-Erfassung fehlgeschlagen für Seiten: "
                    + ", ".join(map(str, sorted(unfinished))),
                )
            guard.save()
            continue
        if document.page_count < 1:
            # Not a page document: an empty page range must never count as complete capture.
            continue
        try:
            await _read_pdf_pages(project, document, client, guard)
        except PauseRequested:
            project.run.status = "paused"
            guard.save()
            return False
        document.read_complete = {s.id for s in document.sections} >= {
            f"p{n}" for n in range(1, document.page_count + 1)
        }
        store.save(project)
    project.run.stage = "document_structuring"
    record("stage.changed", stage="document_structuring")
    project.run.current_document = None
    project.run.current_page = None
    return True
