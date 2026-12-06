"""Offline contract checks; all provider answers are explicit local test doubles."""

import asyncio
import io
import zipfile
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError

from app.adapters.inbound.api.projects import preserve_original
from app.adapters.outbound.copilot.copilot_models import resolve_budgets, task_timeout
from app.adapters.outbound.documents.documents import read_document
from app.adapters.outbound.documents.word_reader import WORD_IMPORT_VERSION
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.document_structure import (
    REJECTED_ELEMENT,
    decode_structure,
    document_bundles,
    source_units,
    structure_document,
    structure_id_map,
    structure_payload,
    validate_structure,
)
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.retrieval import (
    assert_complete_coverage,
    document_fragments,
    validate_citations,
)
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner, isolated_json_call
from app.application.ingestion.preprocessing import prepare_documents
from app.domain.evidence_models import DocumentStructureResponse, ReferenceResponse, SourceCitation
from app.domain.models import Project, Requirement, Run, Section, StartRequest, Supplier

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def word(body, extras=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W}" xmlns:r="{R}" xmlns:a="urn:drawing"><w:body>{body}</w:body></w:document>',
        )
        for name, content in (extras or {}).items():
            archive.writestr(name, content)
    return stream.getvalue()


def p(text, props=""):
    return f"<w:p>{props}<w:r><w:t xml:space='preserve'>{text}</w:t></w:r></w:p>"


def image_word(count=1):
    binary = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(binary, format="PNG")
    return word(
        p("Bildbezug")
        + '<w:p><w:r><w:drawing><a:blip r:embed="img"/></w:drawing></w:r></w:p>' * count,
        {
            "word/media/picture.png": binary.getvalue(),
            "word/_rels/document.xml.rels": '<Relationships><Relationship Id="img" Target="media/picture.png"/></Relationships>',
        },
    )


def test_word_inventory_preserves_auxiliary_sources_table_spans_and_version_ids():
    data = word(
        p("  Einleitung  ", '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>')
        + '<w:tbl><w:tblGrid><w:gridCol w:w="100"/><w:gridCol w:w="100"/></w:tblGrid>'
        '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge w:val="restart"/></w:tcPr>'
        + p("Kopf [mm]")
        + "</w:tc></w:tr>"
        '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge/></w:tcPr>'
        + p("Wert")
        + "</w:tc></w:tr></w:tbl>"
        '<w:p><w:r><w:t>Fußnote</w:t><w:footnoteReference w:id="1"/><w:endnoteReference w:id="2"/></w:r>'
        "<w:r><w:txbxContent>" + p("Textfeld") + "</w:txbxContent></w:r></w:p>"
        '<w:sectPr><w:headerReference r:id="head"/><w:footerReference r:id="foot"/></w:sectPr>',
        {
            "word/styles.xml": f'<w:styles xmlns:w="{W}"><w:style w:styleId="Heading1"><w:name w:val="Überschrift 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>',
            "word/header1.xml": f'<w:hdr xmlns:w="{W}">{p("Kopfzeile")}</w:hdr>',
            "word/footer1.xml": f'<w:ftr xmlns:w="{W}">{p("Fußzeile")}</w:ftr>',
            "word/footnotes.xml": f'<w:footnotes xmlns:w="{W}"><w:footnote w:id="1">{p("Ausnahme Fußnote")}</w:footnote></w:footnotes>',
            "word/endnotes.xml": f'<w:endnotes xmlns:w="{W}"><w:endnote w:id="2">{p("Endnote")}</w:endnote></w:endnotes>',
            "word/_rels/document.xml.rels": '<Relationships><Relationship Id="head" Target="header1.xml"/><Relationship Id="foot" Target="footer1.xml"/></Relationships>',
        },
    )
    document = read_document("Quelle.docx", data, "reference")
    assert document.importer_version == WORD_IMPORT_VERSION and document.read_complete
    assert document.sections[0].text == "  Einleitung  "
    assert document.sections[0].kind == "paragraph"  # style hint is NOT a semantic heading
    assert "Heading1" in document.structure_metadata["styles"]
    table = next(s for s in document.sections if s.kind == "table")
    rows = table.blocks[0]["rows"]
    assert rows[0]["cells"][0]["grid_span"] == 2
    assert rows[1]["cells"][0]["v_merge"] == "continue"
    texts = [s.text for s in document.sections if s.text]
    assert texts[:4] == ["  Einleitung  ", "Kopf [mm]", "Wert", "Fußnote"]
    assert {"Textfeld", "Ausnahme Fußnote", "Endnote", "Kopfzeile", "Fußzeile"} <= set(texts)
    ids = {s.id for s in document.sections}
    assert len(ids) == len(document.sections)
    assert all(set(s.related_ids) <= ids for s in document.sections)
    assert all(s.source_part and s.source_path for s in document.sections)
    assert read_document("Quelle.docx", data, "reference").sections == document.sections
    changed = read_document("Quelle.docx", data + b"version", "reference")
    assert ids.isdisjoint({s.id for s in changed.sections})


def test_unsupported_objects_are_never_reported_as_complete(tmp_path):
    data = word("<w:p><w:r><w:object/>" + '<a:blip r:embed="missing"/>' * 2 + "</w:r></w:p>")
    document = read_document("Quelle.docx", data, "reference")
    assert len(document.unprocessed_objects) == 1 and len(document.images) == 2
    project = Project(
        name="Offline",
        is_demo=False,
        documents=[document],
        requirements=[],
        suppliers=[],
        run=Run(**resolve_budgets({"context_tokens": 328000, "max_output_tokens": 128000})),
    )
    store = ProjectStore(tmp_path)
    for _ in range(2):
        assert asyncio.run(prepare_documents(project, object(), store))
        [notice] = project.analysis.processing_issues.values()
        assert (notice.status, notice.document_id) == ("warning", document.id)
        assert "3" in notice.reason
    assert not document.read_complete


def test_word_images_checkpoint_separately_and_bind_model_and_original(tmp_path, monkeypatch):
    from app.application.ingestion.vision_reader import WordImageReading

    data = image_word()
    document = read_document("Bild.docx", data, "reference")
    preserve_original(tmp_path, document, data)
    project = Project(
        name="Offline",
        is_demo=False,
        documents=[document],
        requirements=[],
        suppliers=[],
        run=Run(
            model="gpt-5.6-luna",
            reasoning_effort="medium",
            reader_reasoning_effort="medium",
            **resolve_budgets({"context_tokens": 328000, "max_output_tokens": 128000}),
        ),
    )
    store, calls = ProjectStore(tmp_path), []

    async def read(*args, **options):
        calls.append(options)
        return WordImageReading(
            complete=True,
            transcription="24 V",
            description="Anschlussplan",
            uncertainties=["Kleine Beschriftung"],
            is_blank=False,
        ), {}

    monkeypatch.setattr("app.application.ingestion.preprocessing.read_word_image", read)
    asyncio.run(prepare_documents(project, object(), store))
    assert document.read_complete and document.images[0].status == "completed"
    assert next(s for s in document.sections if s.kind == "image").text == "24 V"
    assert (
        next(s for s in document.sections if s.kind == "visual_description").text == "Anschlussplan"
    )
    asyncio.run(prepare_documents(project, object(), store))
    assert len(calls) == 1
    project.run.reader_reasoning_effort = "high"
    asyncio.run(prepare_documents(project, object(), store))
    assert len(calls) == 2
    assert len([s for s in document.sections if s.kind == "visual_description"]) == 1


def test_parallel_word_images_finish_in_flight_and_resume_in_document_order(tmp_path, monkeypatch):
    from app.application.ingestion.vision_reader import WordImageReading

    async def scenario():
        project = project_fixture()
        document = read_document("Bilder.docx", image_word(6), "reference")
        project.documents = [document]
        project.run.text_concurrency = 1
        store = ProjectStore(tmp_path)
        calls, release = [], asyncio.Event()
        ids = [image.id for image in document.images]

        async def read(client, doc, image, *_args, **_kwargs):
            calls.append(image.id)
            if len(calls) == 4:
                project.run.pause_requested = True
                release.set()
            await asyncio.wait_for(release.wait(), 2)
            return WordImageReading(
                complete=True,
                transcription=image.id,
                description="Bild",
                uncertainties=[],
                is_blank=False,
            ), {}

        monkeypatch.setattr("app.application.ingestion.preprocessing.read_word_image", read)
        assert not await prepare_documents(project, None, store)
        assert calls == ids[:4]
        assert not document.read_complete
        assert [i.status for i in document.images] == ["completed"] * 4 + ["pending"] * 2
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        project.run.pause_requested = False
        assert await prepare_documents(project, None, store)
        assert calls == ids
        document = project.documents[0]
        assert document.read_complete
        assert [s.text for s in document.sections if s.kind == "image"] == ids
        images = [s for s in document.sections if s.kind in {"image", "visual_description"}]
        assert all(
            description.parent_id == image.id
            for image, description in zip(images[::2], images[1::2], strict=True)
        )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "context,prompt,expected",
    [(328000, 50000, 50000), (1050000, 922000, 80000), (60000, 55000, 51807)],
)
def test_budgets_use_prompt_limit_and_answer_reserve(context, prompt, expected):
    requested = StartRequest(mode="copilot")
    result = resolve_budgets(
        {"context_tokens": context, "max_prompt_tokens": prompt, "max_output_tokens": 128000}
    )
    assert requested.job_input_tokens is requested.output_tokens is None
    assert result["job_input_tokens"] == expected and result["output_tokens"] == 128000
    assert result["job_input_tokens"] + result["context_reserve_tokens"] < context
    # Response space is resolved for the actual serialized prompt, not the input ceiling.


def test_short_quote_accepted_empty_or_invented_quote_rejected():
    doc = read_document("r.txt", b"Zum Lieferumfang gehoert die Montage.", "reference")
    citation = SourceCitation(document_id=doc.id, section_id=doc.sections[0].id, quote="Montage")
    validate_citations([citation], document_fragments(doc, 9999))
    for text in ("", " \t\n"):
        with pytest.raises(ValidationError):
            SourceCitation(document_id=doc.id, section_id=doc.sections[0].id, quote=text)
    with pytest.raises(ValueError):
        validate_citations(
            [citation.model_copy(update={"quote": "Wartung"})], document_fragments(doc, 9999)
        )


@pytest.mark.parametrize(
    "field,value",
    # v0.1.11: a wrong section_id whose quote occurs elsewhere is relocated, not rejected.
    [("document_id", "foreign"), ("quote", "Erfundene Aussage")],
)
def test_invalid_evidence_identifies_nested_response_field(field, value):
    from app.application.analysis.pipeline.evidence_pipeline import _validate_condition_packet
    from app.domain.evidence_models import ConditionPacket

    doc = read_document("a.txt", b"Montage enthalten", "offer")
    evidence = {
        "document_id": doc.id,
        "section_id": doc.sections[0].id,
        "quote": "Montage",
        field: value,
    }
    result = ConditionPacket.model_validate(
        {
            "complete": True,
            "requirement_id": "r",
            "condition_results": [
                {
                    "complete": True,
                    "condition_id": "c",
                    "status": "fulfilled",
                    "rationale": "Montage ist enthalten.",
                    "evidence": [evidence],
                }
            ],
        }
    )
    with pytest.raises(ValueError) as caught:
        _validate_condition_packet(
            result, document_fragments(doc, 9999), {"id": "r", "condition_specs": [{"id": "c"}]}
        )
    feedback = caught.value.validation_feedback[0]
    assert feedback["field"] == ["condition_results", 0, "evidence", 0, field]
    assert feedback["rule"] and feedback["reason"]


def test_nested_tables_and_content_controls_preserve_separate_grids_and_order():
    inner = (
        '<w:tbl><w:tblGrid><w:gridCol w:w="40"/><w:gridCol w:w="60"/></w:tblGrid><w:tr><w:tc>'
        + p("Innen links")
        + "</w:tc><w:tc>"
        + p("Innen rechts")
        + "</w:tc></w:tr></w:tbl>"
    )
    outer = (
        '<w:tbl><w:tblPr><w:tblW w:w="100"/></w:tblPr><w:tblGrid><w:gridCol w:w="100"/></w:tblGrid><w:sdt><w:sdtContent><w:tr><w:sdt><w:sdtContent><w:tc>'
        + p("Vorher")
        + inner
        + p("Nachher")
        + "</w:tc></w:sdtContent></w:sdt></w:tr></w:sdtContent></w:sdt></w:tbl>"
    )
    doc = read_document("Verschachtelt.docx", word(outer), "reference")
    tables = [s for s in doc.sections if s.kind == "table"]
    assert [len(t.blocks[0]["grid"]) for t in tables] == [1, 2]
    assert tables[0].blocks[0]["properties"][0]["tag"] == "tblPr"
    assert len(tables[0].blocks[0]["rows"][0]["cells"]) == 1
    assert [s.text for s in doc.sections if s.text] == [
        "Vorher",
        "Innen links",
        "Innen rechts",
        "Nachher",
    ]


def test_external_word_link_is_preserved_as_metadata_without_fetching():
    url = "https://example.invalid/technical/specification#section-2"
    data = word(
        '<w:p><w:hyperlink r:id="link"><w:r><w:t>Technischer Verweis</w:t></w:r></w:hyperlink></w:p>',
        {
            "word/_rels/document.xml.rels": f'<Relationships><Relationship Id="link" Target="{url}" TargetMode="External"/></Relationships>'
        },
    )
    doc = read_document("Verweis.docx", data, "reference")
    relationship = doc.sections[0].blocks[0]["fields"][0]["relationship"]
    assert relationship["target"] == url and relationship["external"]
    assert doc.sections[0].text == "Technischer Verweis"


def test_character_styles_keep_their_format_definition_as_a_hint():
    data = word(
        '<w:p><w:r><w:rPr><w:rStyle w:val="Emphasis"/></w:rPr><w:t>Nur im Dauerbetrieb</w:t></w:r></w:p>',
        {
            "word/styles.xml": f'<w:styles xmlns:w="{W}"><w:style w:type="character" w:styleId="Emphasis"><w:rPr><w:b/></w:rPr></w:style></w:styles>'
        },
    )
    document = read_document("Format.docx", data, "reference")
    assert "Emphasis" in document.structure_metadata["styles"]
    assert document.sections[0].blocks[0]["style_ids"] == ["Emphasis"]
    assert document.sections[0].kind == "paragraph"


def test_structure_partition_rejects_duplicates_missing_and_foreign_context():
    def response(primary, context=None):
        return DocumentStructureResponse(
            complete=True,
            groups=[
                {
                    "topic": "Thema",
                    "role": "content",
                    "primary_ids": primary,
                    "context_ids": context or [],
                }
            ],
        )

    validate_structure(response(["a", "b"], ["a"]), ["a", "b"], ["a", "b"])
    for value in (response(["a"]), response(["a", "a", "b"]), response(["a", "b"], ["invented"])):
        with pytest.raises(ValueError):
            validate_structure(value, ["a", "b"], ["a", "b"])


def project_fixture():
    reference = read_document(
        "Referenz.docx",
        word(p("Im Lieferumfang verbindlich enthalten:") + p("Montage")),
        "reference",
    )
    offer = read_document(
        "Angebot.docx",
        word(p("Leistungsumfang") + p("Die Montage ist im Festpreis enthalten.")),
        "offer",
    )
    criterion = Requirement(
        id="c-montage", title="Montage", text="Montage im Lieferumfang", source="Offline-Kriterium"
    )
    return Project(
        name="Lokaler Funktionstest",
        is_demo=False,
        documents=[reference, offer],
        requirements=[criterion],
        catalog_requirements=[criterion],
        suppliers=[Supplier(id="a", name="Anbieter", document_id=offer.id)],
        run=Run(
            status="running",
            model="gpt-5.6-luna",
            reasoning_effort="medium",
            **resolve_budgets(
                {"context_tokens": 328000, "max_prompt_tokens": 200000, "max_output_tokens": 128000}
            ),
        ),
    )


class SemanticModel:
    def __init__(self):
        self.calls = []

    async def run_structured_task(self, kind, payload, *_):
        self.calls.append((kind, payload))
        if kind in {"document_structuring", "document_structure_boundary"}:
            ids = payload["primary_ids"]
            return {
                "complete": True,
                "groups": [
                    {
                        "topic": "Lieferumfang",
                        "role": "content",
                        "primary_ids": ids,
                        "context_ids": [ids[0]],
                    }
                ],
            }
        fragments = payload.get("source_fragments", [])
        if kind == "mapping":
            return {
                "complete": True,
                "rows": [
                    {
                        "id": r["id"],
                        "matches": [{"criterion_id": "c-montage", "rationale": "Montage"}],
                    }
                    for r in payload["requirements"]
                ],
            }
        if kind == "claim_routing":
            return {
                "complete": True,
                "routes": [
                    {"claim_id": c["id"], "requirement_ids": ["c-montage"], "rationale": "Montage"}
                    for c in payload["claims"]
                ],
            }
        fragment = (
            next(f for f in fragments if f["text"] == "Montage")
            if kind == "reference"
            else next(f for f in fragments if "Festpreis" in f["text"])
        )
        evidence = [
            {
                "document_id": fragment["document_id"],
                "section_id": fragment["section_id"],
                "quote": fragment["text"],
            }
        ]
        if kind == "reference":
            assert any("verbindlich" in f["text"] for f in fragments)
            return {
                "complete": True,
                "requirements": [
                    {
                        "title": "Montage",
                        "text": "Montage muss enthalten sein.",
                        "evidence": evidence,
                        "priority": "Muss",
                    }
                ],
                "context_scope": "local",
            }
        if kind == "claim_extraction":
            return {
                "complete": True,
                "claims": [{"text": fragment["text"], "evidence": evidence, "scope": "local"}],
            }
        assert kind == "comparison"
        assert any("verbindlich" in f["text"] for f in fragments)
        return {
            "complete": True,
            "requirement_id": payload["requirement"]["id"],
            "condition_results": [
                {
                    "condition_id": c["id"],
                    "complete": True,
                    "status": "fulfilled",
                    "rationale": "Montage ist ausdrücklich enthalten.",
                    "evidence": evidence,
                }
                for c in payload["requirement"]["condition_specs"]
            ],
        }


def test_pipeline_smoke_preserves_context_short_quotes_and_resume(tmp_path):
    async def scenario():
        project, model, store = project_fixture(), SemanticModel(), ProjectStore(tmp_path)
        assert await run_evidence_pipeline(project, model, store)
        assert project.results[0].status == "fulfilled"
        assert len(project.analysis.requirements) == 1
        assert project.analysis.requirements[0].evidence[0].quote == "Montage"
        assert len([c for c in model.calls if c[0] == "document_structuring"]) == 2
        assert len([c for c in model.calls if c[0] == "reference"]) == 1
        assert len(project.analysis.stages) == 8  # includes duplicate check; scoring is separate
        before = len(model.calls)
        restored_store = ProjectStore(tmp_path)
        restored = restored_store.get(project.id)
        for plan in restored.analysis.document_plans.values():
            assert plan.model_id_maps
            for job_id, aliases in plan.model_id_maps.items():
                raw = restored.analysis.jobs[job_id].result
                assert {i for group in raw["groups"] for i in group["primary_ids"]} <= set(aliases)
                assert set(aliases.values()) <= set(plan.spans)
        restored.run.status = "running"
        assert await run_evidence_pipeline(restored, model, restored_store)
        assert len(model.calls) == before

    asyncio.run(scenario())


def test_boundary_split_retains_the_previous_model_group_as_context(tmp_path, monkeypatch):
    """A seam review must not strand the second half of a previously joined sentence."""
    import app.application.analysis.pipeline.document_structure as structure

    document = read_document(
        "Fortsetzung.docx",
        word(
            p("Der Produktwechsel umfasst Reinigung und Wiederanlauf")
            + p("Originalseite 14")
            + p("bis zum Erreichen des geforderten Nutzungsgrades.")
            + p("Ein weiteres Thema.")
        ),
        "reference",
    )
    original = document.model_dump()
    units = source_units(document)
    identifiers = list(units)
    # Simulate the actual budget planner's two windows; the real runner still
    # builds and validates every original-text prompt and response.
    monkeypatch.setattr(
        structure,
        "_windows",
        lambda *_: [dict(list(units.items())[:3]), dict(list(units.items())[3:])],
    )

    class Model:
        async def run_structured_task(self, kind, payload, *_):
            if kind == "document_structuring":
                groups = [{"topic": "Wechsel", "primary_ids": payload["primary_ids"]}]
            else:
                # The model splits the joined sentence and returns only the
                # backward context link, exactly as in the captured real failure.
                groups = [
                    {"topic": "Beginn", "primary_ids": ["e1"]},
                    {"topic": "Seite", "primary_ids": ["e2"], "role": "metadata"},
                    {"topic": "Fortsetzung", "primary_ids": ["e3"], "context_ids": ["e1"]},
                    {"topic": "Weiteres", "primary_ids": ["e4"]},
                ]
            for group in groups:
                group.setdefault("role", "content")
            return {"complete": True, "groups": groups}

    async def scenario():
        project = project_fixture()
        project.documents = [document]
        runner = StructuredTaskRunner(project, Model(), ProjectStore(tmp_path))
        plan = await structure_document(document, runner)
        project.analysis.document_plans[document.id] = plan
        first = next(g for g in plan.groups if identifiers[0] in g.primary_ids)
        assert identifiers[2] in first.context_ids
        assert identifiers[3] not in first.context_ids
        bundles = document_bundles(document, plan)
        bundle = next(b for b in bundles if any(f.section_id == identifiers[0] for f in b.primary))
        assert any("Nutzungsgrades" in f.text for f in bundle.context)
        assert document.model_dump() == original

    asyncio.run(scenario())


def test_structure_aliases_preserve_text_provenance_and_exact_context():
    document = read_document(
        "IDs.docx", word(p("Verbindlich: e1 ist Originaltext") + p("Montage")), "reference"
    )
    units = source_units(document)
    before = document.model_dump()
    aliases = structure_id_map(units)
    first, second = list(units)
    payload = structure_payload(
        document,
        units,
        neighbor_plans=[
            {
                "topic": "Lieferumfang",
                "role": "content",
                "primary_ids": [second],
                "context_ids": [first],
                "uncertainty": "",
            }
        ],
    )
    assert payload["primary_ids"] == ["e1", "e2"]
    assert payload["elements"][0]["text"] == "Verbindlich: e1 ist Originaltext"
    assert payload["elements"][0]["section_id"] == first
    assert payload["neighbor_plans"][0]["context_ids"] == ["e1"]
    response = DocumentStructureResponse.model_validate(
        {
            "complete": True,
            "groups": [
                {
                    "topic": "Lieferumfang",
                    "role": "content",
                    "primary_ids": ["e1", "e2"],
                    "context_ids": ["e1"],
                }
            ],
            "global_context_ids": ["e1"],
        }
    )
    decoded = decode_structure(response, aliases)
    assert decoded.groups[0].primary_ids == [first, second]
    assert decoded.groups[0].context_ids == decoded.global_context_ids == [first]
    assert response.groups[0].primary_ids == ["e1", "e2"]
    assert document.model_dump() == before
    for invalid in (["e1", "e99"], ["e1", "e1"], ["e1"], [first, second]):
        bad = response.model_copy(deep=True)
        bad.groups[0].primary_ids = invalid
        with pytest.raises(ValueError):
            decode_structure(bad, aliases)


@pytest.mark.parametrize("kind", ["reference", "claim_extraction"])
def test_extraction_context_is_kept_but_cannot_be_repeated_as_a_new_primary_statement(
    tmp_path, kind
):
    from app.application.analysis.pipeline.document_structure import SourceBundle
    from app.application.analysis.pipeline.source_extraction import (
        bundle_source_task,
        validate_source_response,
    )
    from app.application.analysis.prompts.prompt_registry import CLAIMS, EXTRACT
    from app.domain.evidence_models import ClaimExtractionResponse

    async def scenario():
        project = project_fixture()
        document = project.documents[0]
        units = list(source_units(document).values())
        context, primary = units
        bundle = SourceBundle(
            id="owned", topic="Lieferumfang", role="content", primary=[primary], context=[context]
        )
        observed = []
        response_model = ReferenceResponse if kind == "reference" else ClaimExtractionResponse
        field = "requirements" if kind == "reference" else "claims"

        def answer(fragment):
            item = {
                "text": fragment.text,
                "evidence": [
                    {
                        "document_id": fragment.document_id,
                        "section_id": fragment.section_id,
                        "quote": fragment.text,
                    }
                ],
            }
            if kind == "reference":
                item["title"] = "Lieferumfang"
            return {"complete": True, field: [item]}

        class Model:
            async def run_structured_task(self, task, payload, *_):
                observed.append(payload)
                if task == "citation_correction":
                    return {
                        "complete": True,
                        "rows": [
                            {
                                "id": payload["items"][0]["id"],
                                "evidence": answer(primary)[field][0]["evidence"],
                            }
                        ],
                    }
                return answer(context)

        runner = StructuredTaskRunner(project, Model(), ProjectStore(tmp_path))
        values = await bundle_source_task(
            runner, bundle, kind, EXTRACT if kind == "reference" else CLAIMS, response_model
        )
        assert len(observed) == 2
        assert "primary_fragment_ids" in observed[1]["items"][0]["reasons"][0]
        assert observed[0]["source_fragments"] == observed[1]["source_fragments"]
        assert any(f["text"] == context.text for f in observed[1]["source_fragments"])
        accepted = getattr(values[0][1], field)
        assert len(accepted) == 1
        assert {e.quote for e in accepted[0].evidence} == {context.text, primary.text}
        # The same original is valid in its OWN primary extraction task.
        validate_source_response(response_model.model_validate(answer(context)), units, [context])

    asyncio.run(scenario())


def test_cancel_during_structure_reuses_completed_first_document(tmp_path):
    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        entered = asyncio.Event()

        class Interrupting(SemanticModel):
            async def run_structured_task(self, kind, payload, *args):
                if kind == "document_structuring" and payload["kind"] == "offer":
                    entered.set()
                    await asyncio.Event().wait()
                return await super().run_structured_task(kind, payload, *args)

        task = asyncio.create_task(run_evidence_pipeline(project, Interrupting(), store))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert project.documents[0].id in project.analysis.document_plans
        recovered_store = ProjectStore(tmp_path)
        restored = recovered_store.get(project.id)
        restored.run.status = "running"
        model = SemanticModel()
        assert await run_evidence_pipeline(restored, model, recovered_store)
        assert [p["kind"] for k, p in model.calls if k == "document_structuring"] == ["offer"]

    asyncio.run(scenario())


@pytest.mark.parametrize("repair_overflow", [False, True])
def test_large_structure_uses_bounded_windows_and_original_boundary_text(tmp_path, repair_overflow):
    async def scenario():
        project = project_fixture()
        document = project.documents[0]
        document.sections = [
            Section(
                id=f"s{i}", label=f"Absatz {i}", text=f"Absatz {i}: " + "Originalinhalt. " * 400
            )
            for i in range(5)
        ]
        if repair_overflow:
            document.sections = [
                Section(
                    id=f"s{i}", label=f"Absatz {i}", text=f"Absatz {i}: " + "Originalinhalt. " * 70
                )
                for i in range(20)
            ]
        project.run.job_input_tokens = 8000 if repair_overflow else 14000
        model = SemanticModel()
        runner = StructuredTaskRunner(project, model, ProjectStore(tmp_path))
        original_run = runner.run
        attempted_boundaries = []

        async def run(kind, instruction, payload, *args, **kwargs):
            if kind == "document_structure_boundary":
                attempted_boundaries.append(payload["primary_ids"])
                if repair_overflow and len(attempted_boundaries) == 1:
                    from app.infrastructure.budgeting import BudgetExceededError

                    raise BudgetExceededError("Correction prompt exceeds actual input limit")
            return await original_run(kind, instruction, payload, *args, **kwargs)

        runner.run = run
        plan = await structure_document(document, runner)
        if repair_overflow:
            assert len(attempted_boundaries[1]) < len(attempted_boundaries[0])
        assert any(k == "document_structure_boundary" for k, _ in model.calls)
        fragments = [f for b in document_bundles(document, plan) for f in b.primary]
        assert_complete_coverage(fragments, [document])
        for _, payload in model.calls:
            for e in payload["elements"]:
                source = next(s for s in document.sections if s.id == e["section_id"])
                assert e["text"] == source.text[e["start"] : e["end"]]
        assert all(
            j.input_tokens_bound <= project.run.job_input_tokens
            for j in project.analysis.jobs.values()
        )

    asyncio.run(scenario())


def test_validation_retry_receives_failed_field_and_reason(tmp_path):
    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        fragment = list(source_units(project.documents[0]).values())[1]
        payload = {"source_fragments": [fragment.model_dump()]}
        calls = []

        class Model:
            async def run_structured_task(self, kind, data, *_):
                calls.append(data)
                if "_validation_retry" in data:
                    return {"complete": True, "requirements": []}
                return {
                    "complete": True,
                    "requirements": [
                        {
                            "title": "X",
                            "text": "Montage enthalten",
                            "evidence": [
                                {
                                    "document_id": fragment.document_id,
                                    "section_id": fragment.section_id,
                                    "quote": "",
                                }
                            ],
                        }
                    ],
                }

        runner = StructuredTaskRunner(project, Model(), store)
        await runner.run("reference", "Extraktion", payload, ReferenceResponse)
        error = calls[1]["_validation_retry"]["errors"][0]
        assert error["field"] == ["requirements", 0, "evidence", 0, "quote"]
        assert error["rule"] == "string_too_short" and error["reason"]
        assert len(calls) == 2
        await runner.run("reference", "Extraktion", payload, ReferenceResponse)
        assert len(calls) == 2

    asyncio.run(scenario())


def test_rejected_structure_can_resume_without_repeating_valid_document(tmp_path):
    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        model = SemanticModel()
        normal = model.run_structured_task
        rejected = project.documents[1].id
        failing = True
        calls = []

        async def reply(kind, payload, *args):
            if kind == "document_structuring":
                calls.append(payload["document_id"])
                if payload["document_id"] == rejected and failing:
                    return {
                        "complete": True,
                        "groups": [
                            {"topic": "Fremd", "role": "content", "primary_ids": ["foreign"]}
                        ],
                    }
            if kind == "claim_extraction" and not any(
                "Festpreis" in f["text"] for f in payload["source_fragments"]
            ):
                return {"complete": True, "claims": []}
            return await normal(kind, payload, *args)

        model.run_structured_task = reply
        assert await run_evidence_pipeline(project, model, store)
        assert project.analysis.stages["document_structuring"].status == "partial"
        # The rejected document is no longer dropped: it keeps one block per element
        # with a visible uncertainty until the retried structure replaces it.
        fallback = project.analysis.document_plans[rejected]
        assert REJECTED_ELEMENT in fallback.uncertainties
        assert all(g.role == "uncertain" for g in fallback.groups)
        assert project.documents[0].id in project.analysis.document_plans
        failed = [j for j in project.analysis.jobs.values() if j.response_retry_on_resume]
        assert len(failed) == 1 and failed[0].kind == "document_structuring"
        before = len(calls)
        failing = False
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        project.run.status = "running"
        assert await run_evidence_pipeline(project, model, store)
        assert calls[before:] == [rejected]

    asyncio.run(scenario())


def test_large_calls_use_600_seconds_and_keep_explicit_luna_medium():
    received = {}

    class Session:
        async def send_and_wait(self, prompt, **kwargs):
            received.update(kwargs)
            return SimpleNamespace(data=SimpleNamespace(content='{"complete":true}'))

        async def disconnect(self):
            pass

    class Client:
        async def create_session(self, **kwargs):
            received.update(kwargs)
            return Session()

    asyncio.run(
        isolated_json_call(
            Client(),
            "gpt-5.6-luna",
            "document_structuring",
            {},
            "prompt",
            {},
            reasoning_effort="medium",
            context_tier="default",
        )
    )
    assert received["model"] == "gpt-5.6-luna" and received["reasoning_effort"] == "medium"
    assert received["timeout"] == 600 and received["context_tier"] == "default"
    assert (
        task_timeout("medium", task="reference")
        == task_timeout("medium", task="claim_extraction")
        == 600
    )


def test_legacy_word_is_archived_before_reimport_without_provider(tmp_path, monkeypatch):
    from app.application.workflow.engine import Engine

    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        document = project.documents[0]
        data = word(p("Im Lieferumfang verbindlich enthalten:") + p("Montage"))
        # Bind this synthetic original exactly, independent of ZIP timestamp ticks.
        original = read_document(document.name, data, "reference")
        original.id = document.id
        project.documents[0] = original
        preserve_original(tmp_path, original, data)
        original.importer_version = ""
        original.sections = [Section(id="s1", label="Alter Import", text="Legacy")]
        store.save(project)

        async def stop_before_provider(self, current):
            current.run.status = "paused"
            self.store.save(current)

        monkeypatch.setattr(Engine, "_run", stop_before_provider)
        engine = Engine(store)
        request = StartRequest(
            mode="copilot", model="gpt-5.6-luna", reasoning_effort="medium", consent=True
        )
        engine.start(project, request)
        await engine.tasks[project.id]
        assert store.revision(project.id, 1)["documents"][0]["sections"][0]["text"] == "Legacy"
        assert [s.text for s in project.documents[0].sections] == [
            "Im Lieferumfang verbindlich enthalten:",
            "Montage",
        ]
        assert project.documents[0].importer_version == WORD_IMPORT_VERSION
        revision = project.revision
        engine.start(project, request)
        await engine.tasks[project.id]
        assert project.revision == revision

    asyncio.run(scenario())


def test_output_subdivision_retains_required_intro_in_every_packet(tmp_path):
    from app.application.analysis.pipeline.document_structure import SourceBundle
    from app.application.analysis.pipeline.source_extraction import bundle_source_task

    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        units = list(source_units(project.documents[0]).values())
        bundle = SourceBundle(
            id="bundle", topic="Umfang", role="content", primary=units, context=[units[0]]
        )
        observed = []

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                observed.append(payload)
                assert payload["context_fragment_ids"] == [units[0].id]
                assert any("verbindlich" in f["text"] for f in payload["source_fragments"])
                return {
                    "complete": True,
                    "requirements": [],
                    "uncertainty": "x" * 20000 if len(payload["primary_fragment_ids"]) > 1 else "",
                }

        project.run.output_tokens = 1024
        runner = StructuredTaskRunner(project, Model(), store)
        completed = await bundle_source_task(
            runner, bundle, "reference", "Alle primären Inhalte erfassen", ReferenceResponse
        )
        assert len(observed) == 3 and len(completed) == 2
        assert_complete_coverage(
            [f for primary, _, _ in completed for f in primary], [project.documents[0]]
        )

    asyncio.run(scenario())


def test_word_image_uses_shared_vision_session_with_png_and_separate_fields(tmp_path):
    import base64
    import json

    from app.application.ingestion.vision_reader import read_word_image

    data, received = image_word(), {}
    document = read_document("Bild.docx", data, "reference")
    preserve_original(tmp_path, document, data)

    class Session:
        async def send_and_wait(self, prompt, **kwargs):
            received.update(kwargs)
            return SimpleNamespace(
                data=SimpleNamespace(
                    content=json.dumps(
                        {
                            "complete": True,
                            "transcription": "24 V",
                            "description": "Schaltbild",
                            "uncertainties": [],
                            "is_blank": False,
                        }
                    )
                )
            )

        async def disconnect(self):
            received["closed"] = True

    class Client:
        async def create_session(self, **options):
            received.update(options)
            return Session()

    reading, metadata = asyncio.run(
        read_word_image(
            Client(),
            document,
            document.images[0],
            "gpt-5.6-luna",
            tmp_path,
            reasoning_effort="medium",
            context_tier="default",
        )
    )
    attachment = received["attachments"][0]
    assert base64.b64decode(attachment["data"]).startswith(b"\x89PNG\r\n\x1a\n")
    assert received["available_tools"] == [] and received["closed"]
    assert received["model"] == "gpt-5.6-luna" and received["reasoning_effort"] == "medium"
    assert reading.transcription == "24 V" and reading.description == "Schaltbild"
    assert metadata["image_sha256"] == document.images[0].sha256


def test_word_image_source_endpoint_is_bound_to_project_and_original(client, tmp_path):
    project, data = project_fixture(), image_word()
    document = read_document("Bild.docx", data, "reference")
    store = client.app.state.store
    preserve_original(store.directory, document, data)
    project.documents.append(document)
    store.save(project)
    base = f"/api/projects/{project.id}/documents/{document.id}/images"
    response = client.get(base + "/" + document.images[0].id)
    assert response.status_code == 200 and response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG")
    assert client.get(base + "/foreign").status_code == 404
