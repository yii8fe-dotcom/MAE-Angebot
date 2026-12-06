"""Reading order and short references of requirements for display, chat and export.

Nothing here changes the stored order: later analysis stages fingerprint
`project.requirements` as stored, so sorting the stored list would make finished
work look outdated. The browser applies the same rule in `frontend/src/shared/requirementOrder.ts`.
"""

import re

PREFIX = "ref-"
# Extracted requirements are named `ref-` plus 24 hex characters of a content hash
# (evidence_pipeline). Catalogue IDs may also start with "ref-" (e.g. ref-ventil:01);
# they are readable and stay whole.
HASH_ID = re.compile(r"^ref-[0-9a-f]{24}$")
SHORT_LENGTH = 6
# A prefix shorter than this is too likely to be a coincidence in free chat text.
MIN_PREFIX = 4


def short_references(requirements):
    """Shortest common prefix (at least six characters) that keeps every hash unique.

    Extracted requirements are named `ref-` plus a content hash. Other IDs
    (Excel mandatory criteria, manual requirements) are already readable.
    """
    hashes = {r.id[len(PREFIX) :] for r in requirements if HASH_ID.match(r.id)}
    # A short reference must never read like another requirement's full ID.
    taken = {r.id for r in requirements if not HASH_ID.match(r.id)}
    longest = max(map(len, hashes), default=0)
    length = SHORT_LENGTH
    while length < longest and (
        len({h[:length] for h in hashes}) < len(hashes)
        or any(PREFIX + h[:length] in taken for h in hashes)
    ):
        length += 1
    return {
        r.id: PREFIX + r.id[len(PREFIX) :][:length] if HASH_ID.match(r.id) else r.id
        for r in requirements
    }


def find_requirements(requirements, reference):
    """Requirements named by a full ID or by a unique start of an extracted hash."""
    wanted = reference.strip().strip("[]„“\"'").casefold()
    if not wanted:
        return []
    exact = [r for r in requirements if r.id.casefold() == wanted]
    if exact:
        return exact
    bare = wanted.removeprefix(PREFIX)
    if len(bare) < MIN_PREFIX:
        return []
    return [r for r in requirements if HASH_ID.match(r.id) and r.id[len(PREFIX) :].startswith(bare)]


def _flat(text):
    return " ".join(text.split()).lower()


def _offset(text, quote):
    # Quotes may differ from the stored text in line breaks and spacing only. lower(),
    # not casefold(): the browser (toLowerCase) must find the same place.
    found = _flat(text).find(_flat(quote))
    return found if found >= 0 else len(text)


def source_locations(project):
    """Earliest cited place of each requirement: sort key, page number, document name."""
    ranks = {d.id: index for index, d in enumerate(project.documents)}
    names = {d.id: d.name for d in project.documents}
    sections = {
        d.id: {s.id: (index, s) for index, s in enumerate(d.sections)} for d in project.documents
    }
    located = {}
    for requirement in project.requirements:
        best = None
        for evidence in requirement.evidence:
            entry = sections.get(evidence.document_id, {}).get(evidence.section_id)
            if entry is None:
                continue
            index, section = entry
            key = (ranks[evidence.document_id], index, _offset(section.text, evidence.quote))
            if best is None or key < best[0]:
                best = (key, section.page_number, names[evidence.document_id])
        if best is not None:
            located[requirement.id] = best
    return located


def display_order(project):
    """Requirements in the order of their first quote in the documents.

    Requirements without a located quote (Excel mandatory criteria, manual entries)
    follow in their stored order.
    """
    located = source_locations(project)
    indexed = list(enumerate(project.requirements))
    indexed.sort(
        key=lambda item: (
            item[1].id not in located,
            located[item[1].id][0] if item[1].id in located else (),
            item[0],
        )
    )
    return [requirement for _, requirement in indexed]


def results_in_display_order(project):
    """Judgments by reading order of their requirement, then in supplier order."""
    requirements = {r.id: index for index, r in enumerate(display_order(project))}
    suppliers = {s.id: index for index, s in enumerate(project.suppliers)}
    last = len(requirements) + len(suppliers)
    return sorted(
        project.results,
        key=lambda r: (
            requirements.get(r.requirement_id, last),
            suppliers.get(r.supplier_id, last),
        ),
    )
