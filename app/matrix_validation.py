"""Shared checks for authored requirements before creation, edits and standard promotion."""


def validate_manual_requirements(matrix):
    entries = matrix.manual_requirements
    ids = [r.id for r in entries]
    criteria = {c.id for c in matrix.criteria}
    if len(entries) > 250 or len(ids) != len(set(ids)):
        raise ValueError(
            "Bitte höchstens 250 manuelle Anforderungen mit eindeutigen Kennungen verwenden."
        )
    if any(
        not r.title.strip()
        or not r.text.strip()
        or len(r.criterion_ids) != len(set(r.criterion_ids))
        or set(r.criterion_ids) - criteria
        for r in entries
    ):
        raise ValueError(
            "Manuelle Anforderungen benötigen Titel, Text und gültige Kriterienzuordnungen."
        )
