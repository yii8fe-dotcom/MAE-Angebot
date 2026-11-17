"""Deterministic technical evaluation and explicit eligibility; no model calls."""

import math
from collections.abc import Sequence
from typing import Any

from app.matrix_models import (
    GROUPS,
    Criterion,
    CriterionContribution,
    DecisionSummary,
    MatrixConfiguration,
    SupplierDecision,
    WeightScenario,
)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _active(criteria: Sequence[Criterion]) -> list[Criterion]:
    active = [c for c in criteria if c.active]
    if len({c.id for c in criteria}) != len(criteria):
        raise ValueError("Kriterienkennungen müssen eindeutig sein.")
    if any(c.group_id not in GROUPS for c in active):
        raise ValueError("Unbekannte Kriteriengruppe.")
    return active


def validate_weights(scenario: WeightScenario, criteria: Sequence[Criterion]) -> None:
    """Reject missing/invalid weights; never silently redistribute missing inputs."""
    active = _active(criteria)
    if not active:
        raise ValueError("Mindestens ein aktives Kriterium ist erforderlich.")
    if set(scenario.main) != set(GROUPS):
        raise ValueError("Alle vier Hauptgewichte müssen ausdrücklich gesetzt sein.")
    values = [*scenario.main.values(), *scenario.sub.values()]
    if any(not math.isfinite(v) or v < 0 or v > 1 for v in values):
        raise ValueError("Gewichte müssen endliche Anteile zwischen 0 und 1 sein.")
    if not math.isclose(sum(scenario.main.values()), 1, abs_tol=1e-8):
        raise ValueError("Hauptgewichte müssen zusammen 100 % ergeben.")
    if scenario.main["supplier"] + 1e-8 < scenario.rules.supplier_min:
        raise ValueError("Lieferantengewicht unterschreitet die gewählte Mindestregel.")
    for group, fixed in scenario.rules.fixed_main.items():
        if group not in GROUPS or not math.isfinite(fixed) or not 0 <= fixed <= 1:
            raise ValueError("Ungültige feste Hauptgewichtungsregel.")
        if not math.isclose(scenario.main[group], fixed, abs_tol=1e-8):
            raise ValueError(f"Hauptgewicht {group} widerspricht der gewählten festen Regel.")
    for group in GROUPS:
        ids = [c.id for c in active if c.group_id == group]
        if not ids:
            if scenario.main[group] != 0:
                raise ValueError(f"Gruppe {group} hat Gewicht, aber keine aktiven Kriterien.")
            continue
        if any(i not in scenario.sub for i in ids):
            raise ValueError(f"Untergewichte für {group} sind unvollständig.")
        if not math.isclose(sum(scenario.sub[i] for i in ids), 1, abs_tol=1e-8):
            raise ValueError(f"Aktive Untergewichte für {group} müssen 100 % ergeben.")


def calculate_pairwise_weights(ids: list[str], choices: dict[str, int]) -> dict[str, float]:
    if len(ids) == 1:
        return {ids[0]: 1.0}
    if not ids:
        return {}
    sums = dict.fromkeys(ids, 0.0)
    for index, left in enumerate(ids):
        for right in ids[index + 1 :]:
            key, reverse = f"{left}|{right}", f"{right}|{left}"
            if key in choices and reverse in choices:
                raise ValueError(f"Doppelter Paarvergleich: {key}.")
            raw = choices.get(key)
            if raw is None and reverse in choices:
                raw = 4 - choices[reverse]
            if raw not in (1, 3):
                raise ValueError(f"Paarvergleich {key} fehlt oder ist nicht 1/3.")
            sums[left] += raw
            sums[right] += 4 - raw
    total = sum(sums.values())
    return {key: value / total for key, value in sums.items()}


def main_weights_from_pairwise(
    scenario: WeightScenario, criteria: Sequence[Criterion]
) -> dict[str, float]:
    active = _active(criteria)
    groups = [g for g in GROUPS if any(c.group_id == g for c in active)]
    main = dict.fromkeys(GROUPS, 0.0) | calculate_pairwise_weights(groups, scenario.pairwise_main)
    fixed = scenario.rules.fixed_main
    if fixed:
        if any(
            g not in groups or not math.isfinite(v) or not 0 <= v <= 1 for g, v in fixed.items()
        ):
            raise ValueError("Feste Hauptgewichte sind ungültig oder betreffen leere Gruppen.")
        remaining = 1 - sum(fixed.values())
        free = [g for g in groups if g not in fixed]
        if remaining < -1e-8 or (not free and not math.isclose(remaining, 0, abs_tol=1e-8)):
            raise ValueError("Feste Hauptgewichte sind nicht normalisiert.")
        total = sum(main[g] for g in free)
        for group in free:
            main[group] = main[group] / total * max(0, remaining)
        main.update(fixed)
    minimum = scenario.rules.supplier_min
    if main["supplier"] < minimum:
        if "supplier" in fixed or "supplier" not in groups:
            raise ValueError("Lieferantenminimum widerspricht den festen/aktiven Gruppen.")
        free = [g for g in groups if g != "supplier" and g not in fixed]
        remaining = 1 - minimum - sum(fixed.values())
        total = sum(main[g] for g in free)
        if remaining < 0 or not total:
            raise ValueError("Lieferantenminimum lässt sich nicht einhalten.")
        main["supplier"] = minimum
        for group in free:
            main[group] = main[group] / total * remaining
    return main


def weights_from_pairwise(
    scenario: WeightScenario, criteria: Sequence[Criterion]
) -> WeightScenario:
    """Explicit recalculation action. Direct scenarios are never changed implicitly."""
    active = _active(criteria)
    groups = [g for g in GROUPS if any(c.group_id == g for c in active)]
    main = main_weights_from_pairwise(scenario, criteria)
    sub = {}
    for group in groups:
        ids = [c.id for c in active if c.group_id == group]
        sub.update(calculate_pairwise_weights(ids, scenario.pairwise_sub.get(group, {})))
    result = scenario.model_copy(deep=True, update={"main": main, "sub": sub, "mode": "pairwise"})
    validate_weights(result, criteria)
    return result


def _unique(items: Sequence[Any], fields: tuple[str, ...]) -> dict[tuple, Any]:
    indexed = {}
    for item in items:
        key = tuple(_get(item, f) for f in fields)
        if key in indexed:
            raise ValueError(f"Doppelter Datensatz: {' / '.join(map(str, key))}.")
        indexed[key] = item
    return indexed


def calculate_decision(
    matrix: MatrixConfiguration,
    suppliers: Sequence[Any],
    results: Sequence[Any],
    requirements: Sequence[Any],
    *,
    processing_issues: Sequence[Any] = (),
) -> DecisionSummary:
    """Calculate available scores and compare a shared basis, with explicit open points."""
    scenarios = _unique(matrix.scenarios, ("id",))
    scenario = scenarios.get((matrix.active_scenario_id,))
    if scenario is None:
        raise ValueError("Aktives Gewichtungsszenario fehlt.")
    validate_weights(scenario, matrix.criteria)
    active = _active(matrix.criteria)
    scores = _unique(matrix.scores, ("supplier_id", "criterion_id"))
    must_reviews = _unique(matrix.mandatory_reviews, ("supplier_id", "mandatory_id"))
    assessments = _unique(results, ("supplier_id", "requirement_id"))
    _unique(suppliers, ("id",))
    generated_gates = {f"mandatory:{m.id}" for m in matrix.mandatory}
    must_ids = {
        _get(r, "id")
        for r in requirements
        if str(_get(r, "priority", "")).casefold() in ("muss", "must", "mandatory")
        and _get(r, "id") not in generated_gates
    }
    for criterion in active:
        if criterion.must:
            must_ids.update(criterion.requirement_ids)
    # A manual Muss requirement counts from the moment it is saved, not only after the
    # next analysis copies it into the requirement list: without an assessment it must
    # keep the decision open instead of allowing a final ranking.
    must_ids.update(r.id for r in matrix.manual_requirements if r.priority == "Muss")
    rows = []
    for supplier in suppliers:
        sid = _get(supplier, "id")
        row = SupplierDecision(
            supplier_id=sid, name=_get(supplier, "name", sid), eligibility="eligible"
        )
        checks = []
        for mandatory in matrix.mandatory:
            if not mandatory.active:
                continue
            review = must_reviews.get((sid, mandatory.id))
            status = review.status if review and review.confirmed else "unclear"
            checks.append(status)
            if status == "unclear":
                row.warnings.append(
                    f"Muss-Prüfung {mandatory.title}: fachliche Freigabe fehlt oder ist unklar."
                )
        for requirement_id in must_ids:
            judgment = assessments.get((sid, requirement_id))
            status = _get(judgment, "status") if _get(judgment, "reviewed_at") else None
            if status is None:
                row.warnings.append(
                    f"Muss-Anforderung {requirement_id}: Bewertung fachlich prüfen und bestätigen."
                )
            elif status not in ("fulfilled", "not_fulfilled"):
                row.warnings.append(
                    f"Muss-Anforderung {requirement_id}: Erfüllung ist noch ungeklärt."
                )
            checks.append(
                "fulfilled"
                if status == "fulfilled"
                else "not_fulfilled"
                if status == "not_fulfilled"
                else "unclear"
            )
        for criterion in active:
            if criterion.must and not criterion.requirement_ids:
                review = must_reviews.get((sid, criterion.id))
                checks.append(review.status if review and review.confirmed else "unclear")
                if not review or not review.confirmed:
                    row.warnings.append(
                        "Muss-Kriterium ohne bestätigte Prüfung oder Referenzzuordnung."
                    )
        if "not_fulfilled" in checks:
            row.eligibility = "excluded"
        elif "unclear" in checks:
            row.eligibility = "unclear"
        all_confirmed = True
        for criterion in active:
            review = scores.get((sid, criterion.id))
            points = review.points if review else None
            weight = scenario.main[criterion.group_id] * scenario.sub[criterion.id]
            contribution = 100 * points * weight if points is not None else None
            confirmed = bool(review and review.confirmed)
            for warning in _get(review, "warnings", []) or []:
                row.warnings.append(f"{criterion.title}: {warning}")
            row.contributions.append(
                CriterionContribution(
                    criterion_id=criterion.id,
                    points=points,
                    weight=weight,
                    contribution=contribution,
                    confirmed=confirmed,
                )
            )
            if weight > 0:
                if points is None:
                    row.missing_criteria.append(criterion.id)
                all_confirmed &= confirmed and points is not None
        scored = [c for c in row.contributions if c.weight > 0 and c.points is not None]
        row.scoring_coverage = min(1.0, sum(c.weight for c in scored))
        if scored:
            row.score = sum(c.contribution for c in scored)
        row.ready = bool(
            row.eligibility == "eligible"
            and row.score is not None
            and all_confirmed
            and not row.warnings
        )
        if row.missing_criteria:
            row.warnings.append(
                f"Teilsumme: {row.scoring_coverage:.1%} des Gesamtgewichts bewertet; "
                "fehlende Punkte bleiben offen, Gewichte werden nicht umverteilt."
            )
        if not all_confirmed:
            row.warnings.append("Punkte fehlen oder sind noch nicht fachlich bestätigt.")
        rows.append(row)
    warnings = []
    issues = [i for i in processing_issues if _get(i, "status") != "resolved"]
    if issues:
        warnings.append(
            f"{len(issues)} offene Verarbeitungspunkte; der Gesamtvergleich bleibt vorläufig."
        )
        for row in rows:
            row.ready = False
            row.warnings.append("Verarbeitung ist unvollständig; keine endgültige Rangfolge.")
    eligible = [r for r in rows if r.eligibility != "excluded"]
    complete = bool(eligible) and all(r.ready for r in eligible)
    candidates = [r for r in eligible if r.score is not None]
    shared_ids = [
        c.id
        for c in active
        if scenario.main[c.group_id] * scenario.sub[c.id] > 0
        and candidates
        and all(
            any(v.criterion_id == c.id and v.points is not None for v in r.contributions)
            for r in candidates
        )
    ]
    comparison_coverage = min(
        1.0,
        sum(scenario.main[c.group_id] * scenario.sub[c.id] for c in active if c.id in shared_ids),
    )
    if shared_ids:
        for row in candidates:
            row.ranking_score = sum(
                c.contribution for c in row.contributions if c.criterion_id in shared_ids
            )
        best = max(r.ranking_score for r in candidates)
        worst = min(r.ranking_score for r in candidates)
        for row in candidates:
            row.malus = (
                0.0
                if math.isclose(best, worst, abs_tol=1e-10)
                else ((best - row.ranking_score) / (best - worst) * matrix.max_malus)
            )
        ranked = sorted(candidates, key=lambda r: (-r.ranking_score, r.supplier_id))
        previous = None
        rank = 0
        for index, row in enumerate(ranked, 1):
            if previous is None or not math.isclose(
                row.ranking_score, previous, abs_tol=1e-8, rel_tol=1e-12
            ):
                rank = index
            row.rank = rank
            previous = row.ranking_score
        if not complete:
            warnings.append(
                "Vorläufige Rangfolge und Malus auf gemeinsam bewerteten Kriterien "
                f"({comparison_coverage:.1%} des Gesamtgewichts); "
                "offene Punkte und fachliche Bestätigungen bleiben kenntlich."
            )
        for row in eligible:
            if row.score is None:
                row.warnings.append(
                    "Noch keine Punkte; in der vorläufigen Rangfolge nicht enthalten."
                )
    else:
        warnings.append(
            "Noch keine gemeinsame bewertete Grundlage für eine Rangfolge; "
            "vorhandene Einzelpunkte und Teilsummen bleiben verfügbar."
        )
    for row in rows:
        row.provisional = not row.ready or not complete
    return DecisionSummary(
        scenario_id=scenario.id,
        rows=rows,
        warnings=warnings,
        complete=complete,
        provisional=not complete,
        comparison_coverage=comparison_coverage,
        comparison_criterion_ids=shared_ids,
    )
