"""Catalogue-only duplicate decisions; no source rereading or rewritten requirements."""

from app.application.analysis.processing_issues import resolve_issue
from app.application.analysis.prompts.prompt_registry import DEDUPLICATE
from app.application.analysis.retrieval import unique_citations
from app.domain.evidence_models import RequirementDeduplicationResponse
from app.infrastructure.validation_feedback import invalid_field

PHASE = "requirement_deduplication"


def catalogue_payload(requirements):
    return {
        "requirements": [
            r.model_dump(
                include={"id", "title", "text", "conditions", "priority", "comparison_uncertainty"}
            )
            for r in requirements
        ]
    }


def validate_duplicates(response, requirements):
    """Validate references, not semantic similarity; that decision belongs to the model."""
    known = {r.id for r in requirements}
    assigned = set()
    for index, group in enumerate(response.groups):
        fields = [("keep_id",), *[("duplicate_ids", i) for i in range(len(group.duplicate_ids))]]
        for identifier, field in zip([group.keep_id, *group.duplicate_ids], fields, strict=True):
            if identifier not in known:
                raise invalid_field(
                    "Use an ID from the supplied requirement catalogue.",
                    "groups",
                    index,
                    *field,
                    rule="known_requirement_id",
                )
            if identifier in assigned:
                raise invalid_field(
                    "Each requirement ID may occur only once across all duplicate groups, "
                    "including keep_id and duplicate_ids. Return one non-overlapping group "
                    "for equivalent entries; otherwise keep them separate.",
                    "groups",
                    index,
                    *field,
                    rule="disjoint_duplicate_groups",
                )
            assigned.add(identifier)


def merge_duplicates(requirements, response):
    validate_duplicates(response, requirements)
    records = {r.id: r.model_copy(deep=True) for r in requirements}
    id_map = {r.id: r.id for r in requirements}
    for group in response.groups:
        kept = records[group.keep_id]
        kept.evidence = unique_citations(
            kept.evidence
            + [e for identifier in group.duplicate_ids for e in records[identifier].evidence]
        )
        kept.comparison_uncertainty = "\n".join(
            dict.fromkeys(
                records[i].comparison_uncertainty
                for i in [group.keep_id, *group.duplicate_ids]
                if records[i].comparison_uncertainty.strip()
            )
        )
        for identifier in group.duplicate_ids:
            id_map[identifier] = group.keep_id
    return [records[r.id] for r in requirements if id_map[r.id] == r.id], id_map


async def deduplicate_requirements(project, runner):
    runner.check_pause()
    project.run.stage = PHASE
    project.run.current_requirement = None
    project.run.current_supplier = None
    runner.save()
    raw = project.analysis.extracted_requirements
    response = RequirementDeduplicationResponse(complete=True, groups=[])
    if len(raw) > 1:

        async def identify(_):
            return await runner.run(
                PHASE,
                DEDUPLICATE,
                catalogue_payload(raw),
                RequirementDeduplicationResponse,
                lambda value: validate_duplicates(value, raw),
            )

        # One full catalogue, no arbitrary partitions or source expansion. A rejected
        # response or actual budget overflow leaves every entry intact and records
        # a visible, resumable issue; downstream work can still use the catalogue.
        results = await runner.collect(["catalogue"], identify, phase=PHASE, key=lambda key: key)
        if results:
            response, _ = results[0][1]
    else:
        resolve_issue(project, PHASE, "catalogue")
    runner.assert_current()
    kept, id_map = merge_duplicates(raw, response)
    project.analysis.requirements = kept
    project.analysis.requirement_duplicates = response.groups
    project.analysis.requirement_id_map = id_map
    project.analysis.metrics["extracted_requirements"] = len(raw)
    project.analysis.metrics["deduplicated_requirements"] = len(kept)
    project.analysis.metrics["merged_duplicates"] = len(raw) - len(kept)
    removed = {identifier for identifier, canonical in id_map.items() if identifier != canonical}
    reviewed = sorted(
        {r.requirement_id for r in project.results if r.requirement_id in removed and r.reviewed_at}
    )
    if reviewed:
        # A human review belongs to the merged-away wording; it cannot silently move
        # to the kept entry, but its removal must not go unnoticed either.
        warning = (
            f"{len(reviewed)} fachlich geprüfte Anforderung(en) wurden als Dublette "
            f"zusammengeführt ({', '.join(reviewed)}). Die Prüfung gilt nicht automatisch "
            "für die beibehaltene Anforderung; bitte diese fachlich prüfen."
        )
        if warning not in project.analysis.warnings:
            project.analysis.warnings.append(warning)
    project.results = [r for r in project.results if r.requirement_id not in removed]
    for issue in project.analysis.processing_issues.values():
        if issue.requirement_id in removed:
            issue.status = "resolved"
    runner.save()
    return True
