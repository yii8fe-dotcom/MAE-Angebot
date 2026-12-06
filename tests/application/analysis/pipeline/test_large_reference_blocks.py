"""Large topic blocks must not vanish from the requirement catalogue.

Regression: one imperfect quote among dozens of table rows, or a complete=false answer
for a block that was too large to process, used to discard the WHOLE block. Large
specifications then yielded only the handful of requirements from small sections.
"""

import asyncio
import re

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.retrieval import validate_citations
from app.domain.evidence_models import SourceCitation, SourceFragment
from app.domain.models import Section
from app.domain.processing_issues import open_issues
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project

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

    def __init__(
        self,
        *,
        bad_rows=(),
        persistent_rows=(),
        rejected_block=None,
        bare_rows=(),
        correction_complete=True,
    ):
        super().__init__()
        self.correction_complete = correction_complete
        self.bad_rows, self.persistent_rows = set(bad_rows), set(persistent_rows)
        self.bare_rows = set(bare_rows)
        self.rejected_block = rejected_block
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
        if kind == "citation_correction":
            self.reference_payloads.append(payload)
            rows = []
            for item in payload["items"]:
                for fragment in payload["source_fragments"]:
                    for line in fragment["text"].splitlines():
                        row = ROW.match(line)
                        if row and row.group(2).strip() == item["title"]:
                            rows.append(
                                {
                                    "id": item["id"],
                                    "evidence": [
                                        {
                                            "document_id": fragment["document_id"],
                                            "section_id": fragment["section_id"],
                                            "quote": "foreign"
                                            if int(row.group(1)) in self.persistent_rows
                                            else line,
                                        }
                                    ],
                                }
                            )
            return {"complete": self.correction_complete, "rows": rows}
        if kind == "reference":
            self.reference_payloads.append(payload)
            return self.extract(payload)
        return await super().run_structured_task(kind, payload, schema, model)

    def extract(self, payload):
        primary = [
            f for f in payload["source_fragments"] if f["id"] in payload["primary_fragment_ids"]
        ]
        if self.rejected_block is not None and len(primary) > 1:
            return self.rejected_block
        requirements = []
        for fragment in primary:
            for line in fragment["text"].splitlines():
                row = ROW.match(line)
                if not row and line.startswith("|"):
                    continue
                quote, number = line, int(row.group(1)) if row else None
                if number in self.bare_rows:
                    # Table markup dropped: the tolerant quote check accepts this.
                    quote = " ".join(c.strip() for c in line.strip("|").split("|"))
                if number in self.persistent_rows or number in self.bad_rows:
                    # A value the row does not contain is never accepted.
                    quote = re.sub(r"\d+", "999", line)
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
    [correction] = [p for p in model.reference_payloads if "items" in p]
    assert [item["title"] for item in correction["items"]] == ["Parameter 7", "Parameter 23"]
    assert all(item["reasons"] for item in correction["items"])


def test_valid_correction_rows_count_even_if_the_model_calls_them_incomplete(tmp_path):
    model = SpecificationModel(bad_rows={7, 23}, correction_complete=False)
    project = run(tmp_path, model)
    assert len(project.analysis.extracted_requirements) == 44
    assert project.analysis.reference_complete
    assert not open_issues(project, "reference_extraction")


def test_a_table_row_quoted_without_its_pipes_needs_no_correction(tmp_path):
    model = SpecificationModel(bare_rows={7, 23})
    project = run(tmp_path, model)
    assert len(project.analysis.extracted_requirements) == 44
    assert not [p for p in model.reference_payloads if "items" in p]
    quotes = {
        e.quote
        for r in project.analysis.extracted_requirements
        if r.title in {"Parameter 7", "Parameter 23"}
        for e in r.evidence
    }
    # The stored citation is the original table row, not the model's wording.
    assert quotes == {"7 | Parameter 7 | 106 mm | Muss", "23 | Parameter 23 | 122 mm | Muss"}


def test_block_reported_incomplete_is_corrected_then_split_without_losing_items(tmp_path):
    model = SpecificationModel(rejected_block={"complete": False, "requirements": []})
    project = run(tmp_path, model)
    root = [p for p in model.reference_payloads if len(p["primary_fragment_ids"]) == 4]
    assert len(root) == 2 and "_validation_retry" in root[1]
    assert root[0]["source_fragments"] == root[1]["source_fragments"]
    assert len(project.analysis.extracted_requirements) == 44
    assert project.analysis.reference_complete
    assert not open_issues(project, "reference_extraction")


def test_persistently_rejected_part_keeps_its_validated_siblings_and_stays_visible(tmp_path):
    project = run(tmp_path, SpecificationModel(persistent_rows={23}))
    titles = extracted_titles(project)
    assert "Parameter 23" not in titles
    # Even the other rows of the SAME table page survive.
    assert {t[:40] for t in SMALL} <= titles
    assert {f"Parameter {n}" for n in range(1, 41) if n != 23} <= titles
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
        SourceCitation(document_id="d", section_id="s", quote="B 2"),
        SourceCitation(document_id="d", section_id="s", quote="| A | 1 |"),
        SourceCitation(document_id="d", section_id="x", quote="| C |"),
    ]
    try:
        validate_citations(citations, [fragment])
    except ValueError as error:
        fields = [e["field"] for e in error.validation_feedback]
    assert fields == [["evidence", 0, "quote"], ["evidence", 2, "section_id"]]
