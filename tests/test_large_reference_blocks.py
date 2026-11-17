"""Large topic blocks must not vanish from the requirement catalogue.

Regression: one imperfect quote among dozens of table rows, or a complete=false answer
for a block that was too large to process, used to discard the WHOLE block. Large
specifications then yielded only the handful of requirements from small sections.
"""

import asyncio
import re

from test_evidence_pipeline import FakeModel, fixture_project

from app.evidence_models import SourceCitation, SourceFragment
from app.evidence_pipeline import run_evidence_pipeline
from app.models import Section
from app.processing_issues import open_issues
from app.retrieval import validate_citations
from app.store import ProjectStore

ROW = re.compile(r"^\| (\d+) \| ([^|]+) \| ([^|]+) \|")
SMALL = [
    "Der Lieferant muss eine CE-Konformitätserklärung liefern.",
    "Die Anlage muss mit 400 V Netzspannung betrieben werden.",
    "Der Lieferant muss eine Schulung für 6 Bediener durchführen.",
    "Die Gewährleistung muss mindestens 24 Monate betragen.",
]


def table_page(page):
    rows = [
        f"| {page * 10 + i + 1} | Parameter {page * 10 + i + 1} | {100 + page * 10 + i} mm | Muss |"
        for i in range(10)
    ]
    return "| Nr. | Merkmal | Sollwert | Verbindlichkeit |\n|---|---|---|---|\n" + "\n".join(rows)


def large_specification():
    project = fixture_project()
    project.documents[0].sections = [
        Section(id=f"s{i}", label=f"Seite {i + 1}", text=text) for i, text in enumerate(SMALL)
    ] + [Section(id=f"t{p}", label=f"Seite {5 + p}", text=table_page(p)) for p in range(4)]
    # Product budgets after model discovery: the whole table block fits ONE request.
    project.run.context_tokens = 400_000
    project.run.job_input_tokens = 250_000
    project.run.output_tokens = 128_000
    return project


class SpecificationModel(FakeModel):
    """Groups all table pages into one topic and extracts one requirement per row."""

    def __init__(self, *, bad_rows=(), persistent_rows=(), incomplete_above=None):
        super().__init__()
        self.bad_rows, self.persistent_rows = set(bad_rows), set(persistent_rows)
        self.incomplete_above = incomplete_above
        self.reference_payloads = []

    async def run_structured_task(self, kind, payload, schema, model):
        if kind == "document_structuring" and payload["kind"] == "reference":
            elements = payload["elements"]
            table = [e["id"] for e in elements if e["section_id"].startswith("t")]
            return {
                "complete": True,
                "groups": [
                    {"topic": e["label"], "role": "content", "primary_ids": [e["id"]]}
                    for e in elements
                    if not e["section_id"].startswith("t")
                ]
                + [{"topic": "Technische Anforderungen", "role": "content", "primary_ids": table}],
                "global_context_ids": [],
            }
        if kind == "reference":
            self.reference_payloads.append(payload)
            return self.extract(payload)
        return await super().run_structured_task(kind, payload, schema, model)

    def extract(self, payload):
        primary = [
            f for f in payload["source_fragments"] if f["id"] in payload["primary_fragment_ids"]
        ]
        reported = {
            e["field"][1]
            for e in (payload.get("_validation_retry") or {}).get("errors") or []
            if e["field"][0] == "requirements"
        }
        if self.incomplete_above and len(primary) > self.incomplete_above:
            return {"complete": False, "requirements": []}
        requirements = []
        for fragment in primary:
            for line in fragment["text"].splitlines():
                row = ROW.match(line)
                if not row and line.startswith("|"):
                    continue
                quote, number = line, int(row.group(1)) if row else None
                index = len(requirements)
                if number in self.persistent_rows or (
                    number in self.bad_rows and index not in reported
                ):
                    quote = " ".join(c.strip() for c in line.strip("|").split("|"))
                requirements.append(
                    {
                        "title": row.group(2).strip() if row else line[:40],
                        "text": f"{row.group(2).strip()}: {row.group(3).strip()}" if row else line,
                        "priority": "Muss",
                        "evidence": [
                            {
                                "document_id": fragment["document_id"],
                                "section_id": fragment["section_id"],
                                "quote": quote,
                            }
                        ],
                    }
                )
        return {"complete": True, "requirements": requirements}


def extracted_titles(project):
    return {r.title for r in project.analysis.extracted_requirements}


def run(tmp_path, model):
    project = large_specification()
    asyncio.run(run_evidence_pipeline(project, model, ProjectStore(tmp_path)))
    return project


def test_every_bad_quote_is_reported_so_one_correction_keeps_the_whole_block(tmp_path):
    model = SpecificationModel(bad_rows={7, 23})
    project = run(tmp_path, model)
    assert len(project.analysis.extracted_requirements) == 44
    assert project.analysis.reference_complete
    correction = next(p for p in model.reference_payloads if "_validation_retry" in p)
    rules = [e["rule"] for e in correction["_validation_retry"]["errors"]]
    assert rules == ["nonempty_exact_source_quote", "nonempty_exact_source_quote"]


def test_block_reported_incomplete_is_split_instead_of_dropped(tmp_path):
    project = run(tmp_path, SpecificationModel(incomplete_above=1))
    assert len(project.analysis.extracted_requirements) == 44
    assert project.analysis.reference_complete
    assert not open_issues(project, "reference_extraction")


def test_persistently_rejected_part_keeps_its_validated_siblings_and_stays_visible(tmp_path):
    project = run(tmp_path, SpecificationModel(persistent_rows={23}))
    titles = extracted_titles(project)
    assert "Parameter 23" not in titles
    # Small sections and every other table page survive the rejected part.
    assert {t[:40] for t in SMALL} <= titles
    assert {f"Parameter {n}" for n in [*range(1, 21), *range(31, 41)]} <= titles
    assert not project.analysis.reference_complete
    assert project.analysis.stages["reference_extraction"].status == "partial"
    [issue] = open_issues(project, "reference_extraction")
    assert issue.status == "failed" and issue.fragment_ids


def test_validate_citations_reports_every_invalid_citation():
    fragment = SourceFragment(
        id="f",
        document_id="d",
        section_id="s",
        label="S",
        kind="reference",
        text="| A | 1 |",
        start=0,
        end=9,
    )
    citations = [
        SourceCitation(document_id="d", section_id="s", quote="A 1"),
        SourceCitation(document_id="d", section_id="s", quote="| A | 1 |"),
        SourceCitation(document_id="d", section_id="x", quote="| A |"),
    ]
    try:
        validate_citations(citations, [fragment])
    except ValueError as error:
        fields = [e["field"] for e in error.validation_feedback]
    assert fields == [["evidence", 0, "quote"], ["evidence", 2, "section_id"]]
