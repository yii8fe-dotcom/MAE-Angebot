"""Estimate whether an evaluation case fits model limits and how many calls a run needs.

No model is called. Every check uses the application's own budget logic: the same
estimate, budgets and prompt construction that decide whether a prompt is sent.
Provider tokens are derived from the UTF-8 size with the density measured in 163 live
gpt-5.6-luna calls (median 4.08 bytes per token, 10th percentile 3.27).

    uv run python scripts/measure_scale.py --case evaluation/cases/grossprojekt-montagezentrum

--root runs the identical measurement against another checkout of the application,
for example a worktree of an earlier commit, to compare before and after.
"""

import argparse
import json
import math
import sys
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

# Provider tokens per UTF-8 byte, from stored live calls (see module docstring).
BYTES_PER_TOKEN = {"median": 4.08, "dense": 3.27}
TIERS = {
    "Auto (konservativ 80k/8k)": {
        "context_tokens": 80_000,
        "max_prompt_tokens": 64_000,
        "max_output_tokens": 8_192,
    },
    "128k / 16k": {"context_tokens": 128_000, "max_output_tokens": 16_384},
    "200k / 32k": {"context_tokens": 200_000, "max_output_tokens": 32_000},
    "328k / 128k": {"context_tokens": 328_000, "max_output_tokens": 128_000},
}
PACKET = 10
# Measured median answer per requirement in comparison packets: 512 characters.
ANSWER_CHARS = 512


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def requirement_rows(reference):
    """Plausible catalogue entries from the Lastenheft's parameter tables."""
    rows = []
    for section in reference.sections:
        text = section.text.strip()
        if section.kind == "table_cell" or not text or len(text) < 80:
            continue
        rows.append(text)
    return rows


def packet(rows, start):
    return [
        {
            "id": "ref-" + f"{start + i:024x}",
            "title": rows[(start + i) % len(rows)][:60],
            "text": rows[(start + i) % len(rows)][:320],
            "conditions": "Gilt für alle Stationen der Linie im Dreischichtbetrieb.",
            "priority": "must",
            "criterion_ids": ["k-05-02"],
            "comparison_uncertainty": "",
        }
        for i in range(PACKET)
    ]


def answer(requirements):
    filler = "Das Angebot nennt den geforderten Wert mit Einheit; Bedingungen sind erfüllt. "
    return encoded(
        {
            "results": [
                {
                    "requirement_id": r["id"],
                    "complete": True,
                    "status": "fulfilled",
                    "rationale": (filler * 8)[: ANSWER_CHARS - 120],
                    "evidence": [{"document_id": "d", "section_id": "e12", "quote": "8,87 Mio."}],
                    "clarification": "",
                    "requirement_issue": "",
                }
                for r in requirements
            ]
        }
    )


def provider_tokens(text):
    size = len(text.encode("utf-8"))
    return {k: math.ceil(size / v) for k, v in BYTES_PER_TOKEN.items()}


def measure(root, case_dir):
    sys.path.insert(0, str(root))
    from app.budgeting import BudgetExceededError
    from app.catalogue_comparison import offer_projection
    from app.comparison_sessions import SupplierConversation
    from app.copilot_models import resolve_budgets
    from app.document_structure import _windows, source_units
    from app.documents import read_document
    from app.models import Run
    from app.prompt_registry import SCORE_INSTRUCTION, SYSTEM
    from app.scoring import PointResponse
    from app.structured_tasks import TaskBudget, make_prompt

    case = json.loads((case_dir / "expected.json").read_text(encoding="utf-8"))
    folder = case_dir / "documents"
    reference = read_document(
        case["reference"], (folder / case["reference"]).read_bytes(), "reference"
    )
    offers = {
        label: read_document(name, (folder / name).read_bytes(), "offer")
        for label, name in case["offers"].items()
    }
    strategy = Run().budget_strategy
    rows = requirement_rows(reference)
    requirements = case.get("planted_requirements") or case["catalogue"]["max_requirements"]
    packets = math.ceil(requirements / PACKET)
    report = {
        "root": str(root),
        "strategy": strategy,
        "reference_chars": sum(len(s.text) for s in reference.sections),
        "offers": {},
        "tiers": {},
    }
    projections = {}
    for label, offer in offers.items():
        projection = offer_projection([offer])
        projections[label] = projection
        text = sum(len(s.text) for s in offer.sections)
        report["offers"][label] = {
            "chars": text,
            "view_chars": len(encoded(projection)),
            "view_factor": round(len(encoded(projection)) / text, 2),
        }
    units = source_units(reference)
    for tier, limits in TIERS.items():
        budgets = resolve_budgets(limits)
        budget = TaskBudget.from_run(
            Run(**{k: v for k, v in budgets.items() if k in Run.model_fields})
        )
        runner = SimpleNamespace(budget=budget)
        entry = {
            "input_ceiling": budget.input_tokens,
            "answer_limit": getattr(budget, "session_output_limit", None),
        }
        windows = _windows(reference, units, runner)
        entry["structuring_calls"] = len(windows) + max(0, len(windows) - 1)
        offers_entry = {}
        for label in offers:
            conversation = SupplierConversation(runner, "s", projections[label], "id")
            first = packet(rows, 0)
            try:
                prompt, estimate, available, _ = conversation._prompt(first, False, (), True)
                fits = True
            except BudgetExceededError:
                prompt, estimate, available, fits = encoded(projections[label]), None, None, False
            whole = SYSTEM + prompt
            result = {
                "fits": fits,
                "estimate": estimate if fits else budget.count(whole) + budget.overhead,
                "provider": provider_tokens(whole),
                "answer_room": available,
            }
            # Session: follow-up packets add history until the budget closes the session.
            # A session also closes after comparison_session_limit distinct requirements.
            per_session = max(1, Run().comparison_session_limit // PACKET)
            sessions, sent_input, history, in_session = 1, 0, [], 0
            if fits:
                for index in range(packets):
                    current = packet(rows, index * PACKET)
                    if in_session == per_session:
                        sessions, history, in_session = sessions + 1, [], 0
                    conversation.history = history
                    in_session += 1
                    try:
                        text, *_ = conversation._prompt(current, False, (), not history)
                    except BudgetExceededError:
                        in_session = 1
                        sessions += 1
                        history = []
                        conversation.history = history
                        text, *_ = conversation._prompt(current, False, (), True)
                    sent_input += provider_tokens(
                        SYSTEM + "".join(m["content"] for m in history) + text
                    )["median"]
                    history = [
                        *history,
                        {"role": "user", "content": text},
                        {"role": "assistant", "content": answer(current)},
                    ]
            result["sessions"] = sessions if fits else None
            result["comparison_input_tokens"] = sent_input if fits else None
            offers_entry[label] = result
        entry["offers"] = offers_entry
        scoring = {
            "criterion": {"id": "k", "title": "Kriterium", "explanation": "", "rubric": ""},
            "requirements": packet(rows, 0) * 2,
            "suppliers": [
                {"supplier_id": label, "documents": projections[label], "results": []}
                for label in offers
            ],
            "source_fragments": [],
        }
        try:
            make_prompt("criterion_scoring", SCORE_INSTRUCTION, scoring, PointResponse, budget)
            entry["scoring_fits"] = True
        except BudgetExceededError:
            entry["scoring_fits"] = False
        entry["scoring_provider_tokens"] = provider_tokens(SYSTEM + encoded(scoring))["median"]
        report["tiers"][tier] = entry
    return report


def measure_scoring(root, case_dir, tier, citations_per_result=2):
    """Run the real scoring stage on completed comparisons; the model is a stand-in.

    Each requirement is a parameter row of the Lastenheft, mapped round-robin to the
    profile's criteria. Each supplier result cites that row's cells in its offer, as a
    correct comparison would (stored live runs cited 0.87 sections per result).
    """
    sys.path.insert(0, str(root))
    import asyncio

    from app.copilot_models import resolve_budgets
    from app.documents import read_document
    from app.matrix_import import create_configuration
    from app.matrix_standard import bundled_template
    from app.models import Evidence, Project, Requirement, Result, Supplier
    from app.prompt_registry import SYSTEM
    from app.scoring import _payload, propose_scores

    case = json.loads((case_dir / "expected.json").read_text(encoding="utf-8"))
    folder = case_dir / "documents"
    reference = read_document(
        case["reference"], (folder / case["reference"]).read_bytes(), "reference"
    )
    offers = [
        read_document(name, (folder / name).read_bytes(), "offer")
        for name in case["offers"].values()
    ]
    matrix = create_configuration(bundled_template(), case.get("profile_id"))
    criteria = matrix.criteria

    def rows(document):
        """Row number (e.g. 1.1.1) -> the sections of that table row, in order."""
        found, current = {}, None
        for section in document.sections:
            text = section.text.strip()
            if section.kind == "table_cell" and text[:1].isdigit() and text.count(".") >= 2:
                current = found.setdefault(text, [])
            if current is not None and section.kind == "table_cell":
                current.append(section)
        return found

    reference_rows = rows(reference)
    offer_rows = [rows(o) for o in offers]
    suppliers = [Supplier(id=f"s{i}", name=o.name, document_id=o.id) for i, o in enumerate(offers)]
    requirements, results = [], []
    keys = sorted(reference_rows)
    for index, key in enumerate(keys):
        criterion = criteria[index % len(criteria)]
        text = " | ".join(s.text for s in reference_rows[key])
        requirement = Requirement(
            id=f"req-{index}",
            title=key,
            text=text,
            source=f"{reference.id}/{reference_rows[key][0].id}",
            criterion_ids=[criterion.id],
            priority="Muss",
        )
        criterion.requirement_ids.append(requirement.id)
        requirements.append(requirement)
        for supplier, offer, table in zip(suppliers, offers, offer_rows, strict=True):
            cells = table.get(key, [])
            # Neighbouring rows stand in for additional citations beyond the row itself.
            extra = [
                c
                for k in keys[index + 1 : index + citations_per_result]
                for c in table.get(k, [])[:1]
            ]
            cited = [*cells[-2:], *extra][: max(citations_per_result, 1)]
            results.append(
                Result(
                    requirement_id=requirement.id,
                    supplier_id=supplier.id,
                    status="fulfilled" if cells else "not_evidenced",
                    rationale="Der angebotene Wert erfüllt den Grenzwert.",
                    evidence=[
                        Evidence(document_id=offer.id, section_id=c.id, quote=c.text[:60])
                        for c in cited
                        if c.text.strip()
                    ],
                    mode="copilot",
                    model="offline",
                )
            )
    project = Project(
        name="Skalierung",
        is_demo=False,
        documents=[reference, *offers],
        requirements=requirements,
        suppliers=suppliers,
        results=results,
        matrix=matrix,
    )
    project.run.model = "offline"
    project.run.mode = "copilot"
    project.run.analysis_mode = "catalogue_batched"
    for key, value in resolve_budgets(TIERS[tier]).items():
        if key in type(project.run).model_fields:
            setattr(project.run, key, value)

    class Client:
        def __init__(self):
            self.calls = []

        async def run_structured_task(self, kind, payload, schema, model):
            self.calls.append(provider_tokens(SYSTEM + encoded(payload))["median"])
            return {
                "complete": True,
                "scores": [
                    {"supplier_id": s.id, "points": 10 - 2 * i, "rationale": "Belegt."}
                    for i, s in enumerate(suppliers)
                ],
            }

    class Store:
        def save(self, project):
            pass

    sizes = [provider_tokens(SYSTEM + encoded(_payload(project, c)))["median"] for c in criteria]
    client = Client()
    asyncio.run(propose_scores(project, client, Store()))
    scored = {s.criterion_id for s in project.matrix.scores if s.points is not None}
    return {
        "tier": tier,
        "requirements": len(requirements),
        "criteria": len(criteria),
        "citations_per_result": citations_per_result,
        "payload_tokens_max": max(sizes),
        "payload_tokens_median": sorted(sizes)[len(sizes) // 2],
        # What was actually sent: scoring packs exact repetitions losslessly when the
        # plain payload is over budget. Synthetic offers repeat filler text heavily,
        # so packing shrinks them far more than real offers from different suppliers.
        "sent_tokens_max": max(client.calls, default=0),
        "calls": len(client.calls),
        "criteria_with_points": len(scored),
        "review_required": len(project.analysis.review_required),
    }


def measure_stages(root, case_dir, tier, comparison, scoring):
    """Calls and provider tokens per pipeline stage, without a model.

    Exact for the budget-driven stages (structuring windows, mapping batches,
    comparison sessions, scoring). Extraction is one call per topic block, which the
    model chooses; it is estimated from the Lastenheft's headings.
    """
    sys.path.insert(0, str(root))
    from app import criterion_mapping
    from app.catalogue_comparison import requirement_payload
    from app.copilot_models import resolve_budgets
    from app.document_structure import _windows, source_units, structure_payload
    from app.documents import read_document
    from app.evidence_models import AtomicRequirementRecord
    from app.evidence_pipeline import _criterion_payload
    from app.matrix_import import create_configuration
    from app.matrix_standard import bundled_template
    from app.model_view import compact_fragment, layout_hints
    from app.models import Requirement, Run
    from app.prompt_registry import (
        COMPARISON_PLANNING,
        DEDUPLICATE,
        EXTRACT,
        MAP,
        STRUCTURE,
        STRUCTURE_BOUNDARY,
        SYSTEM,
    )
    from app.structured_tasks import TaskBudget

    def prompt(instruction, payload):
        return provider_tokens(SYSTEM + instruction + encoded(payload))["median"]

    def fits(instruction, payload):
        text = SYSTEM + instruction + encoded(payload)
        return budget.count(text) + budget.overhead <= budget.input_tokens

    case = json.loads((case_dir / "expected.json").read_text(encoding="utf-8"))
    folder = case_dir / "documents"
    reference = read_document(
        case["reference"], (folder / case["reference"]).read_bytes(), "reference"
    )
    budgets = resolve_budgets(TIERS[tier])
    budget = TaskBudget.from_run(Run(**{k: v for k, v in budgets.items() if k in Run.model_fields}))
    units = source_units(reference)
    windows = _windows(reference, units, SimpleNamespace(budget=budget))
    structuring = [prompt(STRUCTURE, structure_payload(reference, w)) for w in windows]
    from app.budgeting import BudgetExceededError
    from app.evidence_models import DocumentStructureResponse
    from app.structured_tasks import make_prompt

    for left, right in pairwise(windows):
        # As structure_document: both whole windows first, halved until the seam fits.
        left_ids, right_ids = list(left), list(right)
        while True:
            seam = {i: units[i] for i in left_ids + right_ids}
            payload = structure_payload(reference, seam)
            try:
                make_prompt(
                    "document_structure_boundary",
                    STRUCTURE_BOUNDARY,
                    payload,
                    DocumentStructureResponse,
                    budget,
                )
                break
            except BudgetExceededError:
                if len(left_ids) >= len(right_ids) and len(left_ids) > 1:
                    left_ids = left_ids[len(left_ids) // 2 :]
                else:
                    right_ids = right_ids[: max(1, len(right_ids) // 2)]
        structuring.append(prompt(STRUCTURE_BOUNDARY, payload))
    layout = layout_hints(reference)
    blocks = sum(1 for h in layout.values() if h.get("heading_level") in (1, 2)) or 1
    fragments = [compact_fragment(f) for f in units.values()]
    rows = requirement_rows(reference)
    count = case.get("planted_requirements") or case["catalogue"]["max_requirements"]
    atomics = [
        AtomicRequirementRecord(
            id=f"ref-{i:024x}",
            title=rows[i % len(rows)][:60],
            text=rows[i % len(rows)][:320],
            priority="Muss",
            evidence=[
                {"document_id": reference.id, "section_id": "s", "quote": rows[i % len(rows)][:60]}
            ],
        )
        for i in range(count)
    ]
    criteria = [
        _criterion_payload(c)
        for c in create_configuration(bundled_template(), case.get("profile_id")).criteria
    ]
    size = getattr(criterion_mapping, "MAPPING_BATCH_SIZE", 1)
    if size > 1:
        from app.prompt_registry import MAP_BATCH

        mapping = [
            prompt(MAP_BATCH, criterion_mapping.batch_payload(atomics[i : i + size], criteria, "h"))
            for i in range(0, count, size)
        ]
    else:
        mapping = [
            prompt(MAP, criterion_mapping.mapping_payload(a, criteria, "h")) for a in atomics
        ]
    catalogue = [
        requirement_payload(Requirement(id=a.id, title=a.title, text=a.text, source="s"))
        for a in atomics
    ]
    offers = comparison["offers"]
    stages = {
        "Strukturierung Lastenheft": (len(structuring), sum(structuring)),
        "Extraktion (Schätzung: Themenblöcke)": (
            blocks,
            prompt(EXTRACT, fragments) + blocks * prompt(EXTRACT, {}),
        ),
        "Dublettenprüfung": (1, prompt(DEDUPLICATE, [a.model_dump() for a in atomics])),
        "Kriterienzuordnung": (len(mapping), sum(mapping)),
        "Paketplanung": (
            1,
            prompt(COMPARISON_PLANNING, {"requirements": catalogue, "criteria": criteria}),
        ),
        "Angebotsvergleich": (
            sum(math.ceil(count / PACKET) for o in offers.values() if o["fits"]),
            sum(o["comparison_input_tokens"] or 0 for o in offers.values()),
        ),
        "Punktvorschläge": (scoring["calls"], scoring["calls"] * scoring["sent_tokens_max"]),
    }
    unfit = [label for label, o in offers.items() if not o["fits"]]
    # Single-call stages: an overflow skips deduplication, and without a packet plan
    # no comparison runs at all.
    single = {
        "Dublettenprüfung": fits(DEDUPLICATE, [a.model_dump() for a in atomics]),
        "Paketplanung": fits(
            COMPARISON_PLANNING, {"requirements": catalogue, "criteria": criteria}
        ),
    }
    return {
        "tier": tier,
        "stages": stages,
        "offers_not_fitting": unfit,
        "single_calls_not_fitting": [k for k, ok in single.items() if not ok],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--json", action="store_true", help="print the raw measurement")
    parser.add_argument(
        "--scoring",
        default="200k / 32k",
        choices=list(TIERS),
        help="run the scoring stage on completed stand-in comparisons at this tier",
    )
    args = parser.parse_args()
    report = measure(args.root.resolve(), args.case.resolve())
    report["scoring_run"] = [
        measure_scoring(args.root.resolve(), args.case.resolve(), args.scoring, n) for n in (2, 7)
    ]
    report["stages"] = measure_stages(
        args.root.resolve(),
        args.case.resolve(),
        args.scoring,
        report["tiers"][args.scoring],
        report["scoring_run"][0],
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return
    print(f"Anwendung: {report['root']} · Schätzstrategie {report['strategy']}")
    print(f"Lastenheft: {report['reference_chars']:,} Zeichen")
    for label, offer in report["offers"].items():
        print(
            f"Angebot {label}: {offer['chars']:,} Zeichen, Modellansicht "
            f"{offer['view_chars']:,} Zeichen ({offer['view_factor']}x)"
        )
    for tier, entry in report["tiers"].items():
        print(f"\n{tier}: Eingabeobergrenze {entry['input_ceiling']:,}")
        print(f"  Strukturierung Lastenheft: {entry['structuring_calls']} Aufrufe")
        for label, offer in entry["offers"].items():
            print(
                f"  {label}: {'passt' if offer['fits'] else 'passt NICHT'} · Schätzung "
                f"{offer['estimate']:,} · Provider ≈ {offer['provider']['median']:,} "
                f"(dicht {offer['provider']['dense']:,}) · Sessions {offer['sessions']}"
            )
        print(
            f"  Punktvorschlag mit 3 vollständigen Angeboten: "
            f"{'passt' if entry['scoring_fits'] else 'passt NICHT'}"
            f" · Provider ≈ {entry['scoring_provider_tokens']:,}"
        )
    for run in report["scoring_run"]:
        print(
            f"\nPunktvorschläge ({run['tier']}, {run['citations_per_result']} Zitate je Ergebnis): "
            f"{run['criteria_with_points']}/{run['criteria']} Kriterien mit Punkten, "
            f"{run['calls']} Aufrufe, Eingabe ≈ {run['payload_tokens_median']:,} "
            f"(max {run['payload_tokens_max']:,}; gesendet max {run['sent_tokens_max']:,}) Token"
        )
    stages = report["stages"]
    print(f"\nAufrufe und Provider-Token je Phase ({stages['tier']}, ohne Korrekturen):")
    for stage, (calls, tokens) in stages["stages"].items():
        print(f"  {stage:<38} {calls:5} Aufrufe  {tokens:12,} Token")
    total = [sum(v[i] for v in stages["stages"].values()) for i in (0, 1)]
    print(f"  {'Summe':<38} {total[0]:5} Aufrufe  {total[1]:12,} Token")
    if stages["offers_not_fitting"]:
        print("  Passt nicht in einen Vergleichsaufruf:", ", ".join(stages["offers_not_fitting"]))
    if stages["single_calls_not_fitting"]:
        print("  Einzelaufruf passt nicht:", ", ".join(stages["single_calls_not_fitting"]))


if __name__ == "__main__":
    main()
