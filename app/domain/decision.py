"""Deterministic technical evaluation and explicit eligibility; no model calls."""

import math
from collections.abc import Sequence
from typing import Any

from app.domain.matrix_models import (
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


BEST_POINTS = 10
# Advisory ("warning") issues are shown where they arise; only real processing
# failures (any other unresolved state) keep the overall comparison provisional.
NON_BLOCKING_ISSUE_STATES = ("resolved", "warning")
MUST_PRIORITIES = ("muss", "must", "mandatory")


def _names(labels: Sequence[str], limit: int = 4) -> str:
    unique = list(dict.fromkeys(labels))
    more = f" und {len(unique) - limit} weitere" if len(unique) > limit else ""
    return ", ".join(unique[:limit]) + more


def _human_status(reviews: dict, supplier_id: str, review_id: str) -> str | None:
    review = reviews.get((supplier_id, review_id))
    status = review.status if review and review.confirmed else None
    return None if status == "unclear" else status


def criteria_without_best(matrix: MatrixConfiguration, supplier_ids: Sequence[str]) -> list[str]:
    """Active criteria with points where no supplier holds the template's best value 10."""
    members = set(supplier_ids)
    missing = []
    for criterion in matrix.criteria:
        if not criterion.active:
            continue
        values = [
            s.points
            for s in matrix.scores
            if s.criterion_id == criterion.id and s.supplier_id in members and s.points is not None
        ]
        if values and not math.isclose(max(values), BEST_POINTS, abs_tol=1e-9):
            missing.append(criterion.id)
    return missing


def calculate_decision(
    matrix: MatrixConfiguration,
    suppliers: Sequence[Any],
    results: Sequence[Any],
    requirements: Sequence[Any],
    *,
    processing_issues: Sequence[Any] = (),
    scores_outdated: Sequence[str] = (),
) -> DecisionSummary:
    """Calculate the technical result autonomously from analysis results and points.

    Analysis results count without a manual release; a person may still correct them.
    Only a violation confirmed by a person excludes a supplier. A Muss violation found
    by the analysis is marked and stays in the ranking. Notes are aggregated per
    supplier so that the result stays readable.
    """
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
    titles = {_get(r, "id"): _get(r, "title") or _get(r, "id") for r in requirements}
    generated_gates = {f"mandatory:{m.id}" for m in matrix.mandatory}
    must_ids = {
        _get(r, "id")
        for r in requirements
        if str(_get(r, "priority", "")).casefold() in MUST_PRIORITIES
        and _get(r, "id") not in generated_gates
    }
    for criterion in active:
        if criterion.must:
            must_ids.update(criterion.requirement_ids)
    # A manual Muss requirement counts from the moment it is saved, not only after the
    # next analysis copies it into the requirement list: without an assessment it keeps
    # the decision open until the analysis has run.
    for requirement in matrix.manual_requirements:
        if requirement.priority == "Muss":
            must_ids.add(requirement.id)
            titles.setdefault(requirement.id, requirement.title)
    rows = []
    for supplier in suppliers:
        sid = _get(supplier, "id")
        row = SupplierDecision(
            supplier_id=sid, name=_get(supplier, "name", sid), eligibility="eligible"
        )
        # (label, status decided by a person, status from the analysis, analysable)
        gates = []
        for mandatory in matrix.mandatory:
            if mandatory.active:
                judgment = assessments.get((sid, f"mandatory:{mandatory.id}"))
                gates.append(
                    (
                        mandatory.title,
                        _human_status(must_reviews, sid, mandatory.id),
                        _get(judgment, "status"),
                        True,
                    )
                )
        for requirement_id in sorted(must_ids):
            judgment = assessments.get((sid, requirement_id))
            status = _get(judgment, "status")
            human = status if _get(judgment, "reviewed_at") else None
            gates.append((titles.get(requirement_id, requirement_id), human, status, True))
        for criterion in active:
            if criterion.must and not criterion.requirement_ids:
                human = _human_status(must_reviews, sid, criterion.id)
                gates.append((criterion.title, human, None, False))
        confirmed_violations, offer_violations, not_confirmed, not_analysed = [], [], [], []
        for label, human, analysis, analysable in gates:
            # A person's decision is authoritative; otherwise the analysis result counts.
            status = human or analysis
            if status == "fulfilled":
                continue
            if status == "not_fulfilled":
                (confirmed_violations if human else offer_violations).append(label)
            elif status is None and analysable:
                not_analysed.append(label)
            else:
                not_confirmed.append(label)
        if confirmed_violations:
            row.eligibility = "excluded"
            row.warnings.append(
                "Ausgeschlossen, Muss-Verstoß bestätigt: " + _names(confirmed_violations)
            )
        elif offer_violations:
            row.eligibility = "flagged"
        if offer_violations:
            row.warnings.append("Muss laut Angebot nicht erfüllt: " + _names(offer_violations))
        if not_confirmed:
            row.warnings.append(
                f"Muss im Angebot nicht ausdrücklich bestätigt ({len(set(not_confirmed))}): "
                + _names(not_confirmed)
            )
        if not_analysed:
            row.warnings.append(
                f"Muss-Prüfung noch nicht analysiert ({len(set(not_analysed))}): "
                + _names(not_analysed)
            )
        for criterion in active:
            review = scores.get((sid, criterion.id))
            points = review.points if review else None
            weight = scenario.main[criterion.group_id] * scenario.sub[criterion.id]
            contribution = 100 * points * weight if points is not None else None
            row.contributions.append(
                CriterionContribution(
                    criterion_id=criterion.id,
                    points=points,
                    weight=weight,
                    contribution=contribution,
                    confirmed=bool(review and review.confirmed),
                )
            )
            if weight > 0 and points is None:
                row.missing_criteria.append(criterion.id)
        scored = [c for c in row.contributions if c.weight > 0 and c.points is not None]
        row.scoring_coverage = min(1.0, sum(c.weight for c in scored))
        if scored:
            row.score = sum(c.contribution for c in scored)
        row.ready = bool(
            row.eligibility != "excluded"
            and row.score is not None
            and not row.missing_criteria
            and not not_analysed
        )
        if row.missing_criteria:
            row.warnings.append(
                f"Teilsumme: {row.scoring_coverage:.1%} des Gesamtgewichts bewertet, "
                f"{len(row.missing_criteria)} Kriterien ohne Punkte."
            )
        rows.append(row)
    warnings = []
    issues = [i for i in processing_issues if _get(i, "status") not in NON_BLOCKING_ISSUE_STATES]
    if issues:
        warnings.append(f"{len(issues)} Verarbeitungsfehler; der Gesamtvergleich bleibt vorläufig.")
        for row in rows:
            row.ready = False
    without_best = criteria_without_best(matrix, [row.supplier_id for row in rows])
    if without_best:
        labels = {c.id: f"{c.position} {c.title}".strip() for c in active}
        warnings.append(
            "Keine 10 in "
            + _names([labels.get(i, i) for i in without_best])
            + ". Je Kriterium erhält die beste Lösung 10 Punkte."
        )
    eligible = [r for r in rows if r.eligibility != "excluded"]
    if scores_outdated:
        warnings.append(
            "Punkte veraltet: "
            + _names(list(scores_outdated), limit=2)
            + ". Analyse starten, um die Punkte neu zu berechnen."
        )
    complete = (
        bool(eligible)
        and all(r.ready for r in eligible)
        and not without_best
        and not scores_outdated
    )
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
                "Vorläufige Rangfolge auf gemeinsam bewerteten Kriterien "
                f"({comparison_coverage:.1%} des Gesamtgewichts)."
            )
        for row in eligible:
            if row.score is None:
                row.warnings.append("Noch keine Punkte; nicht in der Rangfolge.")
    else:
        warnings.append("Noch keine gemeinsame Bewertungsgrundlage für eine Rangfolge.")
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
        criteria_without_best=without_best,
        scores_outdated=list(scores_outdated),
    )
