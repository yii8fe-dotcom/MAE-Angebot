"""Read-only access to one analysis snapshot; no file paths or external tools."""

import json
import re
from collections import Counter

from pydantic import BaseModel, ConfigDict, Field

from .decision import calculate_decision
from .retrieval import (
    document_fragments,
    fingerprint,
    normalized,
    partition_text,
    token_upper_bound,
)


def source_key(project):
    return fingerprint(
        [
            project.id,
            project.revision,
            project.run.id,
            project.matrix.revision if project.matrix else None,
        ]
    )


class SearchRequest(BaseModel):
    query: str = Field(default="", max_length=1000)
    kind: str | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=8, ge=1, le=12)


class ReadRequest(BaseModel):
    source_id: str = Field(max_length=240)


class ChatCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str
    quote: str = Field(min_length=1, max_length=2000)


class ChatAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    complete: bool
    answer: str = Field(min_length=1)
    citations: list[ChatCitation] = Field(default_factory=list, max_length=30)


class AnalysisContext:
    def __init__(self, project):
        self.records = {}
        self.seen = set()
        self.read_bytes = 0
        self.read_limit = 16000
        self.tool_calls = 0
        supplier_names = {s.id: s.name for s in project.suppliers}

        def add(identifier, label, kind, text, **extra):
            for index, (_, _, part) in enumerate(partition_text(text, 6000, overlap=128)):
                key = f"{identifier}:{index}"
                self.records[key] = {"id": key, "label": label, "kind": kind, "text": part, **extra}

        for document in project.documents:
            if not document.active:
                continue
            for fragment in document_fragments(document, 5500):
                add(
                    fragment.id,
                    f"{document.name} · {fragment.label}",
                    "document",
                    fragment.text,
                    document_id=document.id,
                    section_id=fragment.section_id,
                    page_number=fragment.provenance.get("page_number"),
                )
        for requirement in project.requirements:
            add(
                "requirement:" + requirement.id,
                f"{requirement.id} · {requirement.title}",
                "requirement",
                json.dumps(requirement.model_dump(), ensure_ascii=False),
            )
        for result in project.results:
            data = result.model_dump(exclude={"input_fingerprint", "review_source_fingerprint"})
            data["supplier_name"] = supplier_names.get(result.supplier_id, result.supplier_id)
            add(
                f"result:{result.requirement_id}:{result.supplier_id}",
                f"{result.requirement_id} · {data['supplier_name']}",
                "assessment",
                json.dumps(data, ensure_ascii=False),
            )
        for issue in project.analysis.processing_issues.values():
            if issue.status != "resolved":
                add(
                    "processing:" + issue.id,
                    "Offener Verarbeitungspunkt",
                    "processing_issue",
                    issue.model_dump_json(exclude={"validation_feedback"}),
                )
        if project.matrix:
            for field in (
                "criteria",
                "mandatory",
                "mandatory_reviews",
                "manual_requirements",
                "scenarios",
                "scores",
            ):
                for index, item in enumerate(getattr(project.matrix, field, [])):
                    add(
                        f"matrix:{field}:{index}",
                        f"Bewertungsmatrix · {field} · {getattr(item, 'title', getattr(item, 'name', index))}",
                        "matrix",
                        item.model_dump_json(),
                    )
            try:
                decision = calculate_decision(
                    project.matrix,
                    project.suppliers,
                    project.results,
                    project.requirements,
                    processing_issues=tuple(project.analysis.processing_issues.values()),
                    scores_outdated=project.analysis.scores_outdated,
                )
                add(
                    "decision",
                    "Berechnete Entscheidung mit Rangfolge, Freigabestatus und offenen Punkten",
                    "decision",
                    decision.model_dump_json(),
                )
            except ValueError:
                add(
                    "decision",
                    "Entscheidung noch nicht berechenbar",
                    "decision",
                    "Die gespeicherte Matrix ist noch nicht vollständig gültig. Es gibt keine belastbare berechnete Rangfolge.",
                )
        self.overview = {
            "project": project.name,
            "revision": project.revision,
            "is_demo": project.is_demo,
            "requirements": len(project.requirements),
            "assessments": len(project.results),
            "documents": [
                {"name": d.name, "kind": d.kind, "sections": len(d.sections)}
                for d in project.documents
                if d.active
            ],
            "suppliers": [
                {
                    "name": s.name,
                    "statuses": dict(
                        Counter(r.status for r in project.results if r.supplier_id == s.id)
                    ),
                }
                for s in project.suppliers
            ],
            "source_count": len(self.records),
            "active_weight_scenario": project.matrix.active_scenario_id if project.matrix else None,
        }
        add(
            "overview",
            "Übersicht des gespeicherten Vergleichs",
            "overview",
            json.dumps(self.overview, ensure_ascii=False),
        )

    def _count_call(self):
        self.tool_calls += 1
        if self.tool_calls > 32:
            raise ValueError(
                "Source access budget reached for this answer. Ask for a narrower question."
            )

    def search(self, request):
        self._count_call()
        terms = set(re.findall(r"\w+", request.query.casefold()))
        scored = []
        for record in self.records.values():
            if request.kind and record["kind"] != request.kind:
                continue
            haystack = (record["label"] + " " + record["text"]).casefold()
            score = sum(haystack.count(term) for term in terms)
            if terms and not score:
                continue
            scored.append((score, record))
        scored.sort(key=lambda value: (-value[0], value[1]["id"]))
        chosen = scored[request.offset : request.offset + request.limit]
        hits = [{"source_id": r["id"], "label": r["label"], "kind": r["kind"]} for _, r in chosen]
        return self._bounded(
            {
                "total": len(scored),
                "offset": request.offset,
                "hits": hits,
                "next_offset": request.offset + len(chosen)
                if request.offset + len(chosen) < len(scored)
                else None,
                "instruction": (
                    "These are search locations, not read evidence. read_analysis returns the "
                    "full source section. Empty query lists all sources; kind filters document, "
                    "requirement, assessment, matrix, decision, overview or processing_issue."
                ),
            }
        )

    def _bounded(self, value):
        size = token_upper_bound(json.dumps(value, ensure_ascii=True, indent=2)) + 512
        if self.read_bytes + size > self.read_limit:
            return {
                "error": (
                    "Context budget reached. Answer only from sources already read and state "
                    "what remains unchecked. Ask for clarification if evidence is insufficient."
                )
            }
        self.read_bytes += size
        return value

    def read(self, request):
        self._count_call()
        record = self.records.get(request.source_id)
        if record is None:
            return {"error": "Unknown source in this comparison."}
        response = self._bounded(record)
        if response is record:
            self.seen.add(record["id"])
        return response

    def tools(self):
        from copilot import define_tool

        @define_tool(
            name="search_analysis",
            skip_permission=True,
            description=(
                "Search only the saved sources and assessments in this comparison. Use short "
                "terms, or an empty query for a complete paginated source list. Read-only."
            ),
        )
        def search_analysis(params: SearchRequest):
            return self.search(params)

        @define_tool(
            name="read_analysis",
            skip_permission=True,
            description=(
                "Read a complete source section by source_id from search_analysis. Only "
                "sections read this way may be cited. Read-only."
            ),
        )
        def read_analysis(params: ReadRequest):
            return self.read(params)

        return [search_analysis, read_analysis]

    def validate(self, answer):
        if not answer.complete:
            raise ValueError(
                "Copilot hat die Antwort nicht vollständig erstellt. Bitte die Frage eingrenzen oder erneut stellen."
            )
        citations = []
        for citation in answer.citations:
            record = self.records.get(citation.source_id)
            if (
                not record
                or citation.source_id not in self.seen
                or not normalized(citation.quote)
                or normalized(citation.quote) not in normalized(record["text"])
            ):
                raise ValueError(
                    "Die Quellenangabe der Chatantwort konnte nicht bestätigt werden. Bitte erneut fragen."
                )
            citations.append(
                {
                    "source_id": citation.source_id,
                    "label": record["label"],
                    "quote": citation.quote,
                    "document_id": record.get("document_id"),
                    "section_id": record.get("section_id"),
                    "page_number": record.get("page_number"),
                }
            )
        references = [int(n) for n in re.findall(r"\[(\d+)\]", answer.answer)]
        if any(n < 1 or n > len(citations) for n in references):
            raise ValueError("Die Chatantwort verweist auf eine unbekannte Quellenangabe.")
        return citations
