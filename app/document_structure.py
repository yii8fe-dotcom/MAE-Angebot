"""Model-selected semantic groups backed exclusively by immutable source intervals."""

from dataclasses import dataclass, field
from itertools import pairwise

from .budgeting import BudgetExceededError
from .evidence_models import DocumentGroup, DocumentStructurePlan, DocumentStructureResponse
from .prompt_registry import STRUCTURE, STRUCTURE_BOUNDARY
from .retrieval import (
    assert_complete_coverage,
    document_fragments,
    fingerprint,
    fragment_payload,
    model_source_fields,
    partition_text,
)
from .structured_tasks import IncompleteTaskError, TaskValidationError, make_prompt
from .validation_feedback import invalid_field

REJECTED_ELEMENT = (
    "Für ein Originalelement wurde keine gültige Strukturierung geliefert; es bleibt als "
    "eigener Themenblock erhalten. Bezüge zu benachbarten Abschnitten bitte fachlich prüfen."
)
UNCHECKED_SEAM = (
    "Ein Übergang zwischen zwei Lesefenstern konnte nicht gemeinsam geprüft werden; die "
    "Themenblöcke beider Seiten bleiben getrennt. Abschnittsübergreifende Bezüge bitte prüfen."
)


def _rejected_structure(error):
    """A model answer that failed partition/ID checks or reported complete=false."""
    return isinstance(error, (TaskValidationError, IncompleteTaskError)) and getattr(
        error, "response_failure_reason", None
    ) in {"source_validation", "model_incomplete"}


@dataclass
class SourceBundle:
    id: str
    topic: str
    role: str
    primary: list
    context: list = field(default_factory=list)
    uncertainty: str = ""

    @property
    def sources(self):
        return list({f.id: f for f in [*self.primary, *self.context]}.values())

    def payload(self):
        return {
            "topic": self.topic,
            "group_role": self.role,
            "structure_uncertainty": self.uncertainty,
            "primary_fragment_ids": [f.id for f in self.primary],
            "context_fragment_ids": [f.id for f in self.context],
            "source_fragments": [fragment_payload(f) for f in self.sources],
        }


def source_units(document, spans=None):
    """Whole native elements initially. Split intervals exist only after budget overflow."""
    originals = {f.section_id: f for f in document_fragments(document, 8_000_000)}
    if not spans:
        return originals
    result = {}
    for identifier, span in spans.items():
        original = originals[span["section_id"]]
        start, end = span["start"], span["end"]
        if not 0 <= start <= end <= len(original.text):
            raise ValueError("Ungültiger Originalbereich im gespeicherten Strukturplan.")
        result[identifier] = (
            original
            if start == 0 and end == len(original.text)
            else original.model_copy(
                update={
                    "id": "fragment-" + fingerprint([original.id, start, end])[:24],
                    "start": start,
                    "end": end,
                    "text": original.text[start:end],
                }
            )
        )
    assert_complete_coverage(list(result.values()), [document])
    return result


def structure_id_map(units):
    return {f"e{index}": identifier for index, identifier in enumerate(units, 1)}


def decode_structure(response, model_ids):
    """Translate only validated ID fields; original text and model judgments stay intact."""
    validate_structure(response, model_ids, model_ids)
    return response.model_copy(
        update={
            "groups": [
                group.model_copy(
                    update={
                        "primary_ids": [model_ids[i] for i in group.primary_ids],
                        "context_ids": [model_ids[i] for i in group.context_ids],
                    }
                )
                for group in response.groups
            ],
            "global_context_ids": [model_ids[i] for i in response.global_context_ids],
        }
    )


def structure_payload(document, units, *, neighbor_plans=None):
    aliases = {original: alias for alias, original in structure_id_map(units).items()}
    return {
        "document_id": document.id,
        "document_name": document.name,
        "kind": document.kind,
        **model_source_fields({"format_definitions": document.structure_metadata}),
        "primary_ids": list(aliases.values()),
        "elements": [
            {**fragment_payload(f), "id": aliases[identifier]} for identifier, f in units.items()
        ],
        "neighbor_plans": [
            {
                **group,
                "primary_ids": [aliases[i] for i in group["primary_ids"]],
                "context_ids": [aliases[i] for i in group["context_ids"]],
            }
            for group in neighbor_plans or []
        ],
        **(
            {
                "document_reading_warning": "Document capture is incomplete. Structure all available original elements and retain uncertainty about missing content."
            }
            if not document.read_complete
            else {}
        ),
    }


def validate_structure(response, primary_ids, allowed_ids):
    expected, allowed = set(primary_ids), set(allowed_ids)
    primary = [i for g in response.groups for i in g.primary_ids]
    if len(primary) != len(set(primary)) or set(primary) != expected:
        error = ValueError("Jede primäre Element-ID muss genau einmal zugeordnet sein.")
        error.validation_feedback = [
            {
                "field": ["groups", "primary_ids"],
                "rule": "exact_partition",
                "reason": "Assign every supplied primary element ID exactly once.",
                "missing_ids": sorted(expected - set(primary)),
                "foreign_ids": sorted(set(primary) - expected),
            }
        ]
        raise error
    for index, group in enumerate(response.groups):
        if (
            len(group.context_ids) != len(set(group.context_ids))
            or not set(group.context_ids) <= allowed
        ):
            error = ValueError("Kontext enthält doppelte oder unbekannte Element-IDs.")
            error.validation_feedback = [
                {
                    "field": ["groups", index, "context_ids"],
                    "rule": "known_unique_ids",
                    "reason": "Use only existing, unique context element IDs.",
                }
            ]
            raise error
    if (
        len(response.global_context_ids) != len(set(response.global_context_ids))
        or not set(response.global_context_ids) <= allowed
    ):
        raise invalid_field(
            "Globale Kontext-IDs müssen eindeutige vorhandene Elemente bezeichnen.",
            "global_context_ids",
            rule="known_unique_ids",
            model_reason="Global context IDs must refer to unique existing elements.",
        )


def _split_unit(identifier, fragment):
    if len(fragment.text.encode()) <= 256:
        raise BudgetExceededError(
            "Ein Quellelement mit seinen Strukturmetadaten passt nicht ins Budget; keine Kürzung."
        )
    return {
        identifier + ":" + fingerprint([start, end])[:12]: fragment.model_copy(
            update={
                "id": "fragment-" + fingerprint([fragment.id, start, end])[:24],
                "start": fragment.start + start,
                "end": fragment.start + end,
                "text": text,
            }
        )
        for start, end, text in partition_text(
            fragment.text, len(fragment.text.encode()) // 2, overlap=0
        )
    }


def _windows(document, units, runner):
    # Most documents fit. Do not serialize and count every growing paragraph
    # prefix when a single full-document check can establish that fact.
    def fits(candidate):
        try:
            make_prompt(
                "document_structuring",
                STRUCTURE,
                structure_payload(document, candidate),
                DocumentStructureResponse,
                runner.budget,
            )
            return True
        except BudgetExceededError:
            return False

    if fits(units):
        return [units]
    windows = []
    pending = list(units.items())
    while pending:
        low, high, accepted = 1, len(pending), 0
        while low <= high:
            middle = (low + high) // 2
            if fits(dict(pending[:middle])):
                accepted, low = middle, middle + 1
            else:
                high = middle - 1
        if not accepted:
            pending[:1] = list(_split_unit(*pending[0]).items())
        else:
            windows.append(dict(pending[:accepted]))
            del pending[:accepted]
    return windows


FALLBACK_WINDOW = 4


async def structure_document(document, runner, rejections=None):
    """Plan one document. Rejected small windows fall back to one block per element.

    `rejections` collects the final rejection errors of such windows so the caller can
    keep the stage open for a later retry instead of reporting a fully checked plan.
    """
    units = source_units(document)
    jobs, windows, groups, global_ids, uncertainties = [], [], [], set(), []
    model_id_maps = {}
    rejections = [] if rejections is None else rejections

    async def read_window(window):
        model_ids = structure_id_map(window)
        try:
            response, job = await runner.run(
                "document_structuring",
                STRUCTURE,
                structure_payload(document, window),
                DocumentStructureResponse,
                lambda value: validate_structure(value, model_ids, model_ids),
            )
        except (BudgetExceededError, IncompleteTaskError, TaskValidationError) as error:
            from .structured_tasks import can_split

            rejected = _rejected_structure(error)
            if not (can_split(error) or rejected):
                raise
            items = list(window.items())
            if rejected and len(items) <= FALLBACK_WINDOW:
                # A rejected answer must not discard the whole document. Small
                # windows keep each element as its own block (always a valid
                # partition), the missing model judgment stays visible and the
                # stage stays open for a retry. Larger windows are narrowed first,
                # which bounds the extra calls of a persistently failing model.
                windows.append(window)
                groups.extend(
                    DocumentGroup(
                        topic=fragment.label or identifier,
                        role="uncertain",
                        primary_ids=[identifier],
                        uncertainty=REJECTED_ELEMENT,
                    )
                    for identifier, fragment in items
                )
                if REJECTED_ELEMENT not in uncertainties:
                    uncertainties.append(REJECTED_ELEMENT)
                rejections.append((list(window), error))
                return
            if len(items) == 1:
                try:
                    parts = _split_unit(*items[0])
                except BudgetExceededError:
                    raise error from None
                return await read_window(parts)
            middle = len(items) // 2
            await read_window(dict(items[:middle]))
            await read_window(dict(items[middle:]))
            return
        jobs.append(job)
        model_id_maps[job] = model_ids
        response = decode_structure(response, model_ids)
        windows.append(window)
        groups.extend(response.groups)
        global_ids.update(response.global_context_ids)
        if response.uncertainty:
            uncertainties.append(response.uncertainty)

    for window in _windows(document, units, runner):
        runner.check_pause()
        await read_window(window)
    units = {identifier: f for window in windows for identifier, f in window.items()}
    # Reconcile each seam using originals on BOTH sides. Start with complete
    # neighboring windows; only narrow when the serialized boundary prompt is too big.
    for left, right in pairwise(windows):
        runner.check_pause()
        left_ids, right_ids = list(left), list(right)
        response = None
        while True:
            ids = left_ids + right_ids
            boundary_units = {i: units[i] for i in ids}
            hints = [g.model_dump() for g in groups if set(g.primary_ids) & set(ids)]
            # Only IDs which have actual original text in this packet may be cited.
            hints = [
                {
                    **g,
                    "primary_ids": [i for i in g["primary_ids"] if i in boundary_units],
                    "context_ids": [i for i in g["context_ids"] if i in boundary_units],
                }
                for g in hints
            ]
            payload = structure_payload(document, boundary_units, neighbor_plans=hints)
            model_ids = structure_id_map(boundary_units)
            try:
                make_prompt(
                    "document_structure_boundary",
                    STRUCTURE_BOUNDARY,
                    payload,
                    DocumentStructureResponse,
                    runner.budget,
                )
                response, job = await runner.run(
                    "document_structure_boundary",
                    STRUCTURE_BOUNDARY,
                    payload,
                    DocumentStructureResponse,
                    lambda value, scope=model_ids: validate_structure(value, scope, scope),
                )
                break
            except (BudgetExceededError, IncompleteTaskError, TaskValidationError) as error:
                from .structured_tasks import can_split

                if not (can_split(error) or _rejected_structure(error)):
                    raise
                if len(left_ids) == len(right_ids) == 1:
                    # Both windows keep their own validated plan. Dropping the whole
                    # document because one seam cannot be reviewed loses far more.
                    # A rejected answer (not a deterministic size limit) stays open
                    # and is requested again on resume.
                    if _rejected_structure(error):
                        rejections.append((left_ids + right_ids, error))
                    break
                if len(left_ids) >= len(right_ids) and len(left_ids) > 1:
                    left_ids = left_ids[len(left_ids) // 2 :]
                else:
                    right_ids = right_ids[: max(1, len(right_ids) // 2)]
        if response is None:
            if UNCHECKED_SEAM not in uncertainties:
                uncertainties.append(UNCHECKED_SEAM)
            continue
        jobs.append(job)
        model_id_maps[job] = model_ids
        response = decode_structure(response, model_ids)
        # Keep remote parts of earlier groups; carry their declared context and
        # boundary originals to both sides so narrowing never discards a dependency.
        replacement = []
        for group in groups:
            remaining = [i for i in group.primary_ids if i not in boundary_units]
            if remaining:
                replacement.append(
                    group.model_copy(
                        update={
                            "primary_ids": remaining,
                            "context_ids": list(
                                dict.fromkeys(
                                    [
                                        *group.context_ids,
                                        *[i for i in group.primary_ids if i in boundary_units],
                                    ]
                                )
                            ),
                        }
                    )
                )
        for group in response.groups:
            inherited = [
                i
                for old in groups
                if set(old.primary_ids) & set(group.primary_ids)
                for i in [
                    *old.context_ids,
                    *[i for i in old.primary_ids if i not in group.primary_ids],
                ]
            ]
            replacement.append(
                group.model_copy(
                    update={"context_ids": list(dict.fromkeys([*group.context_ids, *inherited]))}
                )
            )
        groups = replacement
        global_ids.update(response.global_context_ids)
        if response.uncertainty:
            uncertainties.append(response.uncertainty)
        if len(boundary_units) < len(left) + len(right):
            uncertainties.append(
                "Übergang an Originalstellen geprüft; entfernte Querverweise außerhalb des begrenzten Lesefensters benötigen fachliche Prüfung."
            )
    result = DocumentStructureResponse(
        complete=True, groups=groups, global_context_ids=sorted(global_ids)
    )
    validate_structure(result, units, units)
    spans = {
        i: {"section_id": f.section_id, "start": f.start, "end": f.end} for i, f in units.items()
    }
    # Recreate stable interval IDs identically on a fresh process and on resume.
    stable = source_units(document, spans)
    assert_complete_coverage(list(stable.values()), [document])
    return DocumentStructurePlan(
        document_id=document.id,
        fingerprint=fingerprint(
            [
                document.model_dump(),
                runner.signature("document_structuring", STRUCTURE, DocumentStructureResponse),
                runner.signature(
                    "document_structure_boundary", STRUCTURE_BOUNDARY, DocumentStructureResponse
                ),
            ]
        ),
        groups=groups,
        global_context_ids=sorted(global_ids),
        uncertainties=uncertainties,
        jobs=jobs,
        element_fingerprint=fingerprint([s.model_dump() for s in document.sections]),
        spans=spans,
        model_id_maps=model_id_maps,
    )


async def structure_documents(project, runner, documents):
    from .evidence_pipeline import _record_coverage
    from .processing_issues import note_issue, resolve_issue

    project.run.stage = "document_structuring"
    project.analysis.coverage = {
        k: v for k, v in project.analysis.coverage.items() if v.phase != "structure"
    }
    for document in documents:
        runner.check_pause()
        warning_key = "reading:" + document.id
        if not document.read_complete:
            note_issue(
                project,
                "document_structuring",
                warning_key,
                warning=True,
                document_id=document.id,
                reason="Die Dokumenterfassung ist unvollständig; vorhandene Originalinhalte werden weiterverarbeitet.",
            )
        else:
            resolve_issue(project, "document_structuring", warning_key)
        if not any(s.text.strip() for s in document.sections):
            project.analysis.document_plans.pop(document.id, None)
            note_issue(
                project,
                "document_structuring",
                document.id,
                warning=True,
                document_id=document.id,
                reason="Keine lesbaren Originalinhalte vorhanden; das Dokument bleibt zur Klärung offen.",
            )
            runner.save()
            continue
        resolve_issue(project, "document_structuring", document.id)
        project.run.current_document = document.id
        runner.save()
        # Use the same durable failure/resume handling as extraction. A terminal
        # rejected structure response must be eligible for an explicit later retry.
        rejections = []
        plans = await runner.collect(
            [document],
            lambda item, rejections=rejections: structure_document(item, runner, rejections),
            phase="document_structuring",
            key=lambda item: item.id,
            target=lambda item: {"document_id": item.id},
        )
        if not plans:
            project.analysis.document_plans.pop(document.id, None)
            continue
        plan = plans[0][1]
        runner.assert_current()
        project.analysis.document_plans[document.id] = plan
        units = source_units(document, plan.spans)
        # The document stays usable with its fallback blocks, but the stage remains
        # open and the rejected answers are requested again on an explicit resume.
        rejected_key = document.id + ":rejected-structure"
        if rejections:
            for _, error in rejections:
                runner.allow_retry_on_resume(error)
            note_issue(
                project,
                "document_structuring",
                rejected_key,
                error=rejections[0][1],
                document_id=document.id,
                fragment_ids=[units[i].id for ids, _ in rejections for i in ids if i in units],
            )
        else:
            resolve_issue(project, "document_structuring", rejected_key)
        for job_id in plan.jobs:
            response = runner.project.analysis.jobs[job_id].result
            for group in response["groups"]:
                for identifier in group["primary_ids"]:
                    source_id = plan.model_id_maps.get(job_id, {}).get(identifier, identifier)
                    _record_coverage(project, runner.store, units[source_id], "structure", job_id)
        for warning in plan.uncertainties:
            if warning not in project.analysis.warnings:
                project.analysis.warnings.append(warning)
        runner.save()
    project.run.current_document = None
    return True


def document_bundles(document, plan):
    if plan.document_id != document.id or plan.element_fingerprint != fingerprint(
        [s.model_dump() for s in document.sections]
    ):
        raise ValueError("Der Strukturplan gehört nicht zur aktuellen Dokumenterfassung.")
    units = source_units(document, plan.spans)
    validate_structure(
        DocumentStructureResponse(
            complete=True, groups=plan.groups, global_context_ids=plan.global_context_ids
        ),
        units,
        units,
    )
    return [
        SourceBundle(
            id=fingerprint([document.id, group.model_dump()]),
            topic=group.topic,
            role=group.role,
            primary=[units[i] for i in group.primary_ids],
            context=[
                units[i] for i in dict.fromkeys([*group.context_ids, *plan.global_context_ids])
            ],
            uncertainty="\n".join(
                text
                for text in (
                    group.uncertainty,
                    "Document capture is incomplete. Missing original content is unknown; retain relevant limitations."
                    if not document.read_complete
                    else "",
                )
                if text
            ),
        )
        for group in plan.groups
    ]


def project_bundles(project, documents):
    return [
        b
        for d in documents
        if d.id in project.analysis.document_plans
        for b in document_bundles(d, project.analysis.document_plans[d.id])
    ]


def expand_context(project, fragments):
    """Original semantic neighbors for a downstream evidence selection."""
    selected = {f.id: f for f in fragments}
    requested = set(selected)
    for document in project.documents:
        plan = project.analysis.document_plans.get(document.id)
        if not document.active or not plan:
            continue
        for bundle in document_bundles(document, plan):
            if any(f.id in requested for f in bundle.primary):
                for source in bundle.sources:
                    selected[source.id] = source
    return list(selected.values())


def split_bundle(bundle):
    if len(bundle.primary) > 1:
        middle = len(bundle.primary) // 2
        parts = [bundle.primary[:middle], bundle.primary[middle:]]
    else:
        parts = [[f] for f in _split_unit(bundle.primary[0].id, bundle.primary[0]).values()]
    return [
        SourceBundle(
            id=fingerprint([bundle.id, [f.id for f in primary]]),
            topic=bundle.topic,
            role=bundle.role,
            primary=primary,
            context=bundle.context,
            uncertainty=bundle.uncertainty,
        )
        for primary in parts
    ]
