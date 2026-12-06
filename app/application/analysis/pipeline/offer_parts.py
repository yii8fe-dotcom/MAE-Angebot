"""Model-selected offer partitions, reconstructed from immutable original intervals."""

import json
from dataclasses import dataclass
from functools import cached_property

from app.adapters.outbound.documents.word_reader import (
    format_fields,
    word_blocks,
    word_blocks_for_span,
)
from app.application.analysis.pipeline.document_structure import (
    document_bundles,
    structure_and_record,
    structure_identity,
)
from app.application.analysis.prompts.prompt_registry import (
    PLAN_OFFER,
    SUBDIVIDE_OFFER,
    prompt_version,
)
from app.application.analysis.retrieval import (
    assert_complete_coverage,
    model_source_fields,
    table_rows_for,
)
from app.application.analysis.tasks.comparison_sessions import SupplierConversation, encoded
from app.domain.evidence_models import OfferPartPlan, OfferSubdivision
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.validation_feedback import invalid_field


def offer_sections(document, sections):
    result = {**document, "sections": sections}
    catalogs = result.pop("format_definitions", {})
    result.update(format_fields(catalogs, (b for s in sections for b in s.get("blocks", ()))))
    return result


def offer_projection(documents):
    projection = []
    for document in documents:
        descriptions = {
            (s.parent_id, s.text) for s in document.sections if s.kind == "visual_description"
        }
        transcriptions = {}
        sections = []
        for section in document.sections:
            data = section.model_dump(
                exclude={"reader_metadata", "reading_attempts", "id", "label", "text"},
                exclude_defaults=True,
            )
            if document.images:
                transcriptions[section.id] = section.text
            for block in data.get("blocks", []):
                if block.get("type") == "visual_reading" and block.get("description"):
                    description = (section.id, block["description"])
                    if description in descriptions:
                        del block["description"]
                    descriptions.add(description)
            if "inline_offset" in section.reader_metadata:
                data["inline_offset"] = section.reader_metadata["inline_offset"]
            sections.append(
                {
                    "id": section.id,
                    "label": section.label,
                    "text": section.text,
                    **model_source_fields(data),
                }
            )
        images = []
        for image in document.images:
            extra = {}
            if image.transcription and image.transcription != transcriptions.get(image.section_id):
                extra["transcription"] = image.transcription
            if image.description and (image.section_id, image.description) not in descriptions:
                extra["description"] = image.description
            if extra or image.status != "completed":
                images.append(
                    {**image.model_dump(include={"id", "section_id", "status", "reason"}), **extra}
                )
        details = model_source_fields(
            {
                "images": images,
                "unprocessed_objects": document.unprocessed_objects,
                "import_warnings": document.warnings,
            }
        )
        if (
            not document.read_complete
            or document.unprocessed_objects
            or any(image.status != "completed" for image in document.images)
        ):
            details["read_complete"] = False
        projection.append(
            offer_sections(
                {
                    "document_id": document.id,
                    "name": document.name,
                    "format_definitions": document.structure_metadata,
                    **details,
                },
                sections,
            )
        )
    return projection


@dataclass
class PartSources:
    label: str
    documents: list
    fragments: list
    identity: str

    @cached_property
    def originals(self):
        return {
            (doc["document_id"], section["id"], section["start"], section["end"]): {
                "document_id": doc["document_id"],
                "document_name": doc["name"],
                "section_id": section["id"],
                **{k: v for k, v in section.items() if k != "id"},
            }
            for doc in self.documents
            for section in doc["sections"]
        }


class PartBudget:
    """Check the actual first prompts. In byte-based strategies a larger envelope with
    at least the same answer demand dominates a smaller one for every identical source."""

    def __init__(self, runner, supplier):
        self.empty = SupplierConversation(runner, supplier.id, [], "", part="Teil 1 von 1")
        self.probes = {}
        self.capacity = runner.full_budget.input_tokens

    def add(self, probe):
        prompt, *_ = probe(self.empty)
        self.capacity = min(self.capacity, self.empty.source_capacity)
        size = len(prompt.encode()) - len(str(json.loads(prompt)["max_output_tokens"]))
        demand = self.empty.minimum_response
        if any(n >= size and m >= demand for n, m in self.probes):
            return
        self.probes = {
            key: call for key, call in self.probes.items() if key[0] > size or key[1] > demand
        }
        self.probes[size, demand] = probe

    def validate(self, part):
        session = SupplierConversation(
            self.empty.runner, self.empty.supplier_id, part.documents, "", part=part.label
        )
        try:
            for probe in self.probes.values():
                probe(session)
        except BudgetExceededError as error:
            raise invalid_field(
                f"{part.label} überschreitet mit Pflichtkontext, Auftrag und Antwort das Budget.",
                "parts",
                rule="part_budget",
            ) from error


class OfferBlocks:
    def __init__(self, documents, projection, plans):
        self.documents = documents
        self.projection = projection
        self.formats = {d["document_id"]: d.get("format_definitions", {}) for d in projection}
        self.uncertainties = {p.document_id: p.uncertainties for p in plans if p.uncertainties}
        self.sections = {(d["document_id"], s["id"]): s for d in projection for s in d["sections"]}
        self.blocks = {}
        self.elements = {}
        for doc, plan in zip(documents, plans, strict=True):
            for bundle in document_bundles(doc, plan):
                block_id = f"b{len(self.blocks) + 1}"
                self.blocks[block_id] = bundle
                for f in bundle.primary:
                    self.elements[f"e{len(self.elements) + 1}"] = (block_id, f)
        self.aliases = {f.id: alias for alias, (_, f) in self.elements.items()}

    @staticmethod
    def visible_fragment(f):
        headers = f.provenance.get("table_context", [])
        kept = [
            h
            for h in headers
            if "table_end" not in h
            or (
                h["start"] < f.end
                and h["table_end"] > f.start
                and not (f.start <= h["start"] and h["end"] <= f.end)
            )
        ]
        if kept == headers:
            return f
        return f.model_copy(update={"provenance": {**f.provenance, "table_context": kept}})

    def section(self, f, *, include_formats=False, present=None):
        """`present`: section IDs sent in the same part; scopes Word table rows."""
        data = self.sections[f.document_id, f.section_id]
        if data.get("blocks"):
            data = {
                **data,
                "blocks": table_rows_for(
                    data["blocks"], {f.section_id} if present is None else present
                ),
            }
        if (f.start or f.end != len(data["text"])) and word_blocks(f):
            data = {
                **data,
                "blocks": word_blocks_for_span(
                    data["blocks"], f.start, f.end, last=f.end == len(data["text"])
                ),
            }
        headers = f.provenance.get("table_context", [])
        return {
            **data,
            "text": f.text,
            "start": f.start,
            "end": f.end,
            **({"table_context": headers} if headers else {}),
            **(
                format_fields(self.formats[f.document_id], data.get("blocks", ()))
                if include_formats
                else {}
            ),
        }

    def descriptions(self, budget):
        sizes = {
            f.id: budget.count(encoded(self.section(f, include_formats=True)))
            for _, f in self.elements.values()
        }
        names = {d.id: d.name for d in self.documents}
        return [
            {
                "id": key,
                "topic": b.topic,
                "role": b.role,
                "document_id": b.primary[0].document_id,
                "document_name": names[b.primary[0].document_id],
                "uncertainty": b.uncertainty,
                "source_tokens": sum(sizes[f.id] for f in b.primary),
                "context_ids": [self.aliases[f.id] for f in b.context],
                "elements": [
                    {
                        "id": self.aliases[f.id],
                        "label": f.label,
                        "section_id": f.section_id,
                        "start": f.start,
                        "end": f.end,
                        "tokens": sizes[f.id],
                    }
                    for f in b.primary
                ],
            }
            for key, b in self.blocks.items()
        ]

    def materialize(self, plan):
        for key in plan.package_context_ids:
            if key not in self.blocks:
                raise invalid_field(f"Unbekannter Paketkontext {key}.", "package_context_ids")
        package_ids = {f.id for key in plan.package_context_ids for f in self.blocks[key].primary}
        package = [f for key in plan.package_context_ids for f in self.blocks[key].sources]
        all_primary, parts = [], []
        plan_identity = fingerprint(plan.model_dump())
        for index, part in enumerate(plan.parts, 1):
            primary, context = [], list(package)
            for key in part.block_ids:
                if key not in self.blocks:
                    raise invalid_field(f"Unbekannter Themenblock {key}.", "parts", index - 1)
                primary.extend(self.blocks[key].primary)
                context.extend(self.blocks[key].context)
            for span in part.intervals:
                if span.element_id not in self.elements:
                    raise invalid_field(f"Unbekannte Originalstelle {span.element_id}.", "parts")
                key, f = self.elements[span.element_id]
                if not (f.start <= span.start <= span.end <= f.end) or (
                    span.start == span.end and f.text
                ):
                    raise invalid_field(f"Ungültiges Intervall für {span.element_id}.", "parts")
                context.extend(self.blocks[key].context)
                primary.append(
                    f.model_copy(
                        update={
                            "start": span.start,
                            "end": span.end,
                            "text": f.text[span.start - f.start : span.end - f.start],
                        }
                    )
                )
            if not primary:
                raise invalid_field(f"Teil {index} enthält keine Hauptstelle.", "parts")
            all_primary.extend(primary)
            by_doc = {}
            context_ids = {f.id for f in context}
            # A complete context interval already carries any primary slice of that same element.
            visible = {
                (f.document_id, f.section_id, f.start, f.end): self.visible_fragment(f)
                for f in [*(f for f in primary if f.id not in context_ids), *context]
            }
            present = {f.section_id for f in visible.values()}
            for f in visible.values():
                section = self.section(f, present=present)
                if f.id in package_ids:
                    section["scope"] = "Applies to the entire offer package."
                by_doc.setdefault(f.document_id, []).append(section)
            docs = [
                offer_sections(d, by_doc.get(d["document_id"], []))
                for d in self.projection
                if d["document_id"] in by_doc or not d["sections"]
            ]
            label = f"Teil {index} von {len(plan.parts)}"
            parts.append(
                PartSources(
                    label, docs, list(visible.values()), fingerprint([plan_identity, label, docs])
                )
            )
        assert_complete_coverage(all_primary, self.documents, disjoint=True)
        return parts


async def describe_subdivisions(runner, blocks, descriptions, limit):
    sizes = {e["id"]: e["tokens"] for b in descriptions for e in b["elements"]}
    for block in descriptions:
        available = limit - sum(sizes[i] for i in block["context_ids"])
        for element in block["elements"]:
            if not 0 < available < element["tokens"] or element["id"] in block["context_ids"]:
                continue
            _, fragment = blocks.elements[element["id"]]
            if not fragment.text:
                continue

            def locate(response, fragment=fragment, element=element):
                boundaries = []
                previous = 0
                for cut in response.cuts:
                    offset = -1
                    for _ in range(cut.occurrence):
                        offset = fragment.text.find(cut.opening, offset + 1)
                        if offset < 0:
                            break
                    if offset <= previous:
                        raise invalid_field(
                            "Schnittstelle fehlt oder liegt außerhalb der Originalreihenfolge.",
                            "cuts",
                        )
                    previous = offset
                    boundaries.append({"start": fragment.start + offset, "topic": cut.topic})
                element["subdivisions"] = boundaries

            await runner.run(
                "offer_element_subdivision",
                SUBDIVIDE_OFFER,
                {
                    "topic": block["topic"],
                    "source_token_budget": available,
                    "source": blocks.section(fragment, include_formats=True),
                },
                OfferSubdivision,
                locate,
                reuse_scope=fragment.id,
            )


async def plan_offer(runner, supplier, documents, projection, budget, *, preferred=None):
    """A probe builds the exact first message for an obligation or evidence sheet."""
    plans = []
    for doc in documents:
        plan = runner.project.analysis.document_plans.get(doc.id)
        if plan is None or plan.fingerprint != structure_identity(doc, runner):
            plan = await structure_and_record(runner.project, runner, doc, "offer_structuring")
        if plan is None and doc.sections:
            raise BudgetExceededError(f"Keine vollständige Gliederung für {doc.name} verfügbar.")
        if plan:
            plans.append(plan)
    planned = {p.document_id for p in plans}
    docs = [d for d in documents if d.id in planned]
    blocks = OfferBlocks(docs, projection, plans)
    payload = {
        "source_token_budget": max(0, int(budget.capacity / runner.project.run.input_token_factor)),
        "blocks": blocks.descriptions(runner.full_budget),
        **({"document_uncertainties": blocks.uncertainties} if blocks.uncertainties else {}),
    }
    parts = []

    def validate(response):
        nonlocal parts
        parts = blocks.materialize(response)
        for part in parts:
            budget.validate(part)

    previous = runner.project.analysis.jobs.get(preferred)
    if (
        previous
        and previous.status == "completed"
        and previous.model == runner.model
        and previous.task_version == prompt_version("offer_part_plan")
        and previous.reasoning_effort == runner.options.get("reasoning_effort")
        and previous.context_tier == runner.options.get("context_tier", "default")
    ):
        prior_blocks = json.loads(previous.prompt)["source_data"]["blocks"]
        for block in prior_blocks:
            for element in block["elements"]:
                element.pop("subdivisions", None)
        if prior_blocks == payload["blocks"]:
            try:
                validate(OfferPartPlan.model_validate(previous.result))
            except ValueError:
                pass
            else:
                return parts, previous.id
    await describe_subdivisions(runner, blocks, payload["blocks"], payload["source_token_budget"])
    _, job_id = await runner.run(
        "offer_part_plan",
        PLAN_OFFER,
        payload,
        OfferPartPlan,
        validate,
        reuse_scope=fingerprint([[p.fingerprint for p in plans], projection, list(budget.probes)]),
    )
    return parts, job_id
