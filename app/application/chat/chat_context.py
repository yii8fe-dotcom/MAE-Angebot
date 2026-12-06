"""Access to one analysis snapshot for the chat; no file paths or external tools.

The chat starts with a briefing of the whole saved comparison (as much as fits the
model's context) and reads original document sections on demand. Answers cite
records with [[source_id]] marks, which become numbered, clickable sources.
Requirements carry their short reference (e.g. ref-11f3a9), the same one the
lists show, so the user and the model name them alike.
"""

import json
import re
from collections import Counter

from pydantic import BaseModel, Field

from app.application.analysis.retrieval import document_fragments, partition_text
from app.domain.decision import calculate_decision
from app.domain.requirement_order import display_order, find_requirements, short_references
from app.infrastructure.budgeting import estimate_tokens
from app.infrastructure.fingerprint import fingerprint

STATUS_LABELS = {
    "fulfilled": "erfüllt",
    "partial": "teilweise erfüllt",
    "not_fulfilled": "nicht erfüllt",
    "not_evidenced": "nicht belegt",
    "contradictory": "widersprüchlich",
}
KIND_LABELS = {"reference": "Lastenheft", "offer": "Angebot", "catalog": "Katalog"}
CITATION = re.compile(r"\[\[([^\[\]\n]{1,600})\]\]")
SHORT_MARK = re.compile(r"^(requirement|result):(ref-[0-9a-fA-F]{4,24})(:.*)?$")
SNIPPET = 160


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
    supplier: str | None = Field(default=None, max_length=200)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=15, ge=1, le=40)


class ReadRequest(BaseModel):
    source_id: str = Field(max_length=240)


def _one_line(text):
    return " ".join(str(text).split())


class AnalysisContext:
    def __init__(self, project, on_activity=None):
        self.project = project
        self.records = {}
        self.read_tokens = 0
        # Tokens left for tool results in this chat session; None means unlimited.
        self.read_limit = None
        self.on_activity = on_activity or (lambda _text: None)
        self.supplier_names = {s.id: s.name for s in project.suppliers}
        self.references = short_references(project.requirements)
        self.document_owner = {
            document_id: supplier.id
            for supplier in project.suppliers
            for document_id in {supplier.document_id, *supplier.document_ids}
        }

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
                    supplier_id=self.document_owner.get(document.id),
                )
        for requirement in project.requirements:
            add(
                "requirement:" + requirement.id,
                f"{self.references[requirement.id]} · {requirement.title}",
                "requirement",
                json.dumps(
                    {"reference": self.references[requirement.id], **requirement.model_dump()},
                    ensure_ascii=False,
                ),
            )
        for result in project.results:
            data = result.model_dump(exclude={"input_fingerprint", "review_source_fingerprint"})
            data["supplier_name"] = self.supplier_names.get(result.supplier_id, result.supplier_id)
            reference = self.references.get(result.requirement_id, result.requirement_id)
            data["reference"] = reference
            add(
                f"result:{result.requirement_id}:{result.supplier_id}",
                f"{reference} · {data['supplier_name']}",
                "assessment",
                json.dumps(data, ensure_ascii=False),
                supplier_id=result.supplier_id,
            )
        self.issues = [
            issue
            for issue in project.analysis.processing_issues.values()
            if issue.status != "resolved"
        ]
        for issue in self.issues:
            add(
                "processing:" + issue.id,
                "Offener Verarbeitungspunkt",
                "processing_issue",
                issue.model_dump_json(exclude={"validation_feedback"}),
                supplier_id=issue.supplier_id,
            )
        self.decision = None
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
                        supplier_id=getattr(item, "supplier_id", None),
                    )
            try:
                self.decision = calculate_decision(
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
                    self.decision.model_dump_json(),
                )
            except ValueError:
                add(
                    "decision",
                    "Entscheidung noch nicht berechenbar",
                    "decision",
                    "Die gespeicherte Matrix ist noch nicht vollständig gültig. Es gibt keine berechnete Rangfolge.",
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
        }
        add(
            "overview",
            "Übersicht des gespeicherten Vergleichs",
            "overview",
            json.dumps(self.overview, ensure_ascii=False),
        )

    # -- briefing -------------------------------------------------------------------

    def briefing(self, budget_tokens):
        """The fullest briefing that fits: quotes, then requirement texts, then reasons go."""
        for level in range(4):
            text = self._briefing(level)
            if estimate_tokens(text) <= budget_tokens:
                return text, level
        return self._briefing(4), 4

    def _briefing(self, level):
        project = self.project
        names = self.supplier_names
        lines = [f"# Angebotsvergleich „{project.name}“ (Prüfversion {project.revision})"]
        if level:
            lines.append(
                "Gekürzte Fassung, damit sie in den Kontext passt: "
                + (
                    "wörtliche Belege"
                    if level == 1
                    else "Belege und Anforderungstexte"
                    if level == 2
                    else "Belege, Anforderungstexte und Begründungen"
                )
                + " fehlen hier und lassen sich mit read_analysis über die Quellenmarken lesen."
            )
        lines += ["", "## Lieferanten und Dokumente"]
        for supplier in project.suppliers:
            lines.append(f"- Lieferant {supplier.name} (supplier_id {supplier.id})")
        for document in project.documents:
            if not document.active:
                continue
            owner = names.get(self.document_owner.get(document.id))
            lines.append(
                f"- Dokument {document.name}: {KIND_LABELS.get(document.kind, document.kind)}"
                + (f" von {owner}" if owner else "")
                + f", {len(document.sections)} Abschnitte (search_analysis kind=document)"
            )
        if self.decision is not None:
            lines += ["", "## Berechnete Entscheidung [[decision]]"]
            for row in sorted(self.decision.rows, key=lambda r: (r.rank is None, r.rank or 0)):
                score = "–" if row.ranking_score is None else f"{row.ranking_score:.2f}"
                lines.append(
                    f"- Rang {row.rank or '–'}: {row.name}, Punktwert {score}, "
                    f"Status {row.eligibility}, Abdeckung {row.scoring_coverage:.0%}"
                    + (f"; Hinweise: {'; '.join(row.warnings)}" if row.warnings else "")
                )
            if self.decision.warnings:
                lines.append("Hinweise zur Entscheidung: " + "; ".join(self.decision.warnings))
        if project.matrix:
            scores = {}
            for index, score in enumerate(project.matrix.scores):
                scores.setdefault(score.criterion_id, []).append((index, score))
            lines += ["", "## Kriterien und Punkte (0–10, beste Lösung 10)"]
            for criterion in project.matrix.criteria:
                if not criterion.active:
                    continue
                lines.append(f"### {criterion.position} {criterion.title}")
                for index, score in scores.get(criterion.id, []):
                    points = "offen" if score.points is None else f"{score.points:g}"
                    detail = f": {_one_line(score.rationale)}" if score.rationale else ""
                    warnings = f" Warnung: {'; '.join(score.warnings)}" if score.warnings else ""
                    lines.append(
                        f"- {names.get(score.supplier_id, score.supplier_id)}: {points}"
                        f"{detail}{warnings} [[matrix:scores:{index}]]"
                    )
        if level < 4:
            results = {(r.requirement_id, r.supplier_id): r for r in project.results}
            lines += [
                "",
                "## Anforderungen und Bewertung je Lieferant (Reihenfolge des Lastenhefts)",
            ]
            for requirement in display_order(project):
                reference = self.references[requirement.id]
                lines.append(
                    f"### {reference} · {requirement.title} "
                    f"({requirement.priority}, {requirement.category}) "
                    f"[[requirement:{reference}]]"
                )
                if level < 2:
                    lines.append(_one_line(requirement.text))
                for supplier in project.suppliers:
                    result = results.get((requirement.id, supplier.id))
                    if result is None:
                        lines.append(f"- {supplier.name}: keine gültige Bewertung")
                        continue
                    line = (
                        f"- {supplier.name}: {STATUS_LABELS.get(result.status, result.status)} "
                        f"[[result:{reference}:{supplier.id}]]"
                    )
                    if level < 3:
                        line += f" – {_one_line(result.rationale)}"
                        if result.clarification:
                            line += f" Klärung: {_one_line(result.clarification)}"
                    lines.append(line)
                    if level == 0:
                        lines += [f"  > „{_one_line(e.quote)}“" for e in result.evidence]
        else:
            lines += [
                "",
                f"## Anforderungen: {len(project.requirements)} – zu groß für den Kontext.",
                "Bewertungen mit search_analysis kind=assessment suchen und lesen.",
            ]
        if self.issues:
            lines += ["", "## Offene Verarbeitungspunkte"]
            for issue in self.issues:
                about = ", ".join(
                    part
                    for part in (
                        self.references.get(issue.requirement_id, issue.requirement_id)
                        if issue.requirement_id
                        else None,
                        names.get(issue.supplier_id) if issue.supplier_id else None,
                        issue.criterion_id,
                    )
                    if part
                )
                lines.append(
                    f"- {issue.phase}{f' ({about})' if about else ''}: "
                    f"{_one_line(issue.reason)} [[processing:{issue.id}]]"
                )
        return "\n".join(lines)

    # -- tools ------------------------------------------------------------------------

    def resolve(self, source_id):
        source_id = source_id.strip()
        record = self.records.get(source_id) or self.records.get(source_id + ":0")
        if record is not None:
            return record
        source_id = self.expand(source_id)
        return self.records.get(source_id) or self.records.get(source_id + ":0")

    def expand(self, source_id):
        """Turn a short reference inside a requirement or result mark into the full ID."""
        match = SHORT_MARK.match(source_id)
        if not match:
            return source_id
        kind, reference, rest = match.groups()
        found = find_requirements(self.project.requirements, reference)
        return f"{kind}:{found[0].id}{rest or ''}" if len(found) == 1 else source_id

    def locate(self, source_id):
        """Document and section of a document excerpt, for evidence the chat attaches."""
        record = self.resolve(source_id)
        if record is None or record["kind"] != "document" or not record.get("section_id"):
            return None
        return record["document_id"], record["section_id"]

    def reload(self, project):
        """Follow a change the chat made; the session's read budget keeps counting."""
        read_tokens, read_limit, on_activity = self.read_tokens, self.read_limit, self.on_activity
        self.__init__(project, on_activity)
        self.read_tokens, self.read_limit = read_tokens, read_limit

    def _supplier_ids(self, supplier):
        if not supplier:
            return None
        wanted = supplier.casefold()
        return {
            identifier
            for identifier, name in self.supplier_names.items()
            if wanted in (identifier.casefold(), name.casefold()) or wanted in name.casefold()
        }

    def search(self, request):
        self.on_activity(f"Sucht „{request.query}“" if request.query else "Listet Quellen")
        terms = set(re.findall(r"\w+", request.query.casefold()))
        suppliers = self._supplier_ids(request.supplier)
        scored = []
        for record in self.records.values():
            if request.kind and record["kind"] != request.kind:
                continue
            if suppliers is not None and record.get("supplier_id") not in suppliers:
                continue
            haystack = (record["label"] + " " + record["text"]).casefold()
            score = sum(haystack.count(term) for term in terms)
            if terms and not score:
                continue
            scored.append((score, record))
        scored.sort(key=lambda value: (-value[0], value[1]["id"]))
        chosen = scored[request.offset : request.offset + request.limit]
        hits = []
        for _, record in chosen:
            text = record["text"]
            folded = text.casefold()
            positions = [folded.find(term) for term in terms if term in folded]
            start = max(0, min(positions) - SNIPPET // 2) if positions else 0
            hits.append(
                {
                    "source_id": record["id"],
                    "label": record["label"],
                    "kind": record["kind"],
                    "snippet": _one_line(text[start : start + SNIPPET]),
                }
            )
        return self._bounded(
            {
                "total": len(scored),
                "offset": request.offset,
                "hits": hits,
                "next_offset": request.offset + len(chosen)
                if request.offset + len(chosen) < len(scored)
                else None,
            }
        )

    def read(self, request):
        record = self.resolve(request.source_id)
        if record is None:
            return {"error": "Unbekannte Quelle in diesem Vergleich."}
        self.on_activity(f"Liest {record['label']}")
        return self._bounded(record)

    def _bounded(self, value):
        size = estimate_tokens(json.dumps(value, ensure_ascii=False))
        if self.read_limit is not None and self.read_tokens + size > self.read_limit:
            return {
                "error": "Der Kontext dieses Chats ist fast voll. Antworte mit dem bereits "
                "Gelesenen und empfiehl für weitere Details einen neuen Chat."
            }
        self.read_tokens += size
        return value

    def tools(self):
        from copilot import define_tool

        @define_tool(
            name="search_analysis",
            skip_permission=True,
            description=(
                "Durchsucht die Quellen dieses Vergleichs: Originaldokumente (kind=document), "
                "Anforderungen, Bewertungen (assessment), Matrix, Entscheidung und offene "
                "Punkte (processing_issue). Optional nach Lieferant filtern. Liefert "
                "source_ids mit kurzem Textausschnitt. Leere Suche listet alle Quellen."
            ),
        )
        def search_analysis(params: SearchRequest):
            return self.search(params)

        @define_tool(
            name="read_analysis",
            skip_permission=True,
            description="Liest eine Quelle vollständig über ihre source_id.",
        )
        def read_analysis(params: ReadRequest):
            return self.read(params)

        return [search_analysis, read_analysis]

    # -- citations ---------------------------------------------------------------------

    def citations(self, text):
        """Replace [[source_id]] marks with [n]; unknown marks are dropped, never fatal."""
        numbers, citations = {}, []

        def replace(match):
            marks = []
            for raw in re.split(r"[,;]\s*", match.group(1)):
                record = self.resolve(raw) if raw.strip() else None
                if record is None:
                    continue
                key = record["id"]
                if key not in numbers:
                    numbers[key] = len(citations) + 1
                    citations.append(
                        {
                            "source_id": key,
                            "label": record["label"],
                            "quote": _one_line(record["text"])[:300]
                            if record["kind"] == "document"
                            else "",
                            "document_id": record.get("document_id"),
                            "section_id": record.get("section_id"),
                            "page_number": record.get("page_number"),
                        }
                    )
                marks.append(f"[{numbers[key]}]")
            return "".join(marks)

        cleaned = CITATION.sub(replace, text)
        cleaned = re.sub(r"[ \t]+([.,;:])", r"\1", cleaned)
        return cleaned, citations
