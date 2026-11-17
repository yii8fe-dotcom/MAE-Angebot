import pytest

from app.decision import calculate_decision, validate_weights, weights_from_pairwise
from app.matrix_models import (
    GROUPS,
    Criterion,
    MandatoryCriterion,
    MandatoryReview,
    MaterialProfile,
    MatrixConfiguration,
    MatrixTemplate,
    ScoreReview,
    WeightRules,
    WeightScenario,
)


def configuration():
    criteria = [
        Criterion(id=g, profile_id="p", position=f"{i}.1", group_id=g, title=g)
        for i, g in enumerate(GROUPS, 1)
    ]
    weights = WeightScenario(main=dict.fromkeys(GROUPS, 0.25), sub=dict.fromkeys(GROUPS, 1.0))
    template = MatrixTemplate(
        id="t",
        filename="test.xlsx",
        sha256="a" * 64,
        profiles=[MaterialProfile(id="p", name="Profile", index=1, criteria=criteria)],
        selected_profile_id="p",
        current_criteria=criteria,
        initial_weights=weights,
        mandatory=[],
    )
    return MatrixConfiguration(
        template=template,
        profile_id="p",
        criteria=criteria,
        scenarios=[weights],
        active_scenario_id=weights.id,
    )


def populate(matrix, points=(10, 8, 6)):
    suppliers = [{"id": str(i), "name": f"Supplier {i}"} for i in range(len(points))]
    matrix.scores = [
        ScoreReview(
            supplier_id=s["id"],
            criterion_id=c.id,
            points=points[i],
            confirmed=True,
            rationale="Reviewed comparative score",
        )
        for i, s in enumerate(suppliers)
        for c in matrix.criteria
    ]
    return suppliers


def test_weighted_scores_and_linear_malus_rank_technical_scores_without_costs():
    matrix = configuration()
    suppliers = populate(matrix)
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.complete
    assert [r.score for r in result.rows] == [1000, 800, 600]
    assert [r.malus for r in result.rows] == pytest.approx([0, 0.025, 0.05])
    assert [r.rank for r in result.rows] == [1, 2, 3]


@pytest.mark.parametrize("points", [(8,), (0,), (0, 0), (10, 10)])
def test_one_equal_and_zero_scores_have_no_division_or_arbitrary_malus(points):
    matrix = configuration()
    suppliers = populate(matrix, points)
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.complete
    assert all(r.malus == 0 and r.rank == 1 for r in result.rows)


def test_score_ties_keep_distinct_suppliers_and_competition_rank():
    matrix = configuration()
    suppliers = populate(matrix, (10, 10, 8))
    result = calculate_decision(matrix, suppliers, [], [])
    assert [r.supplier_id for r in result.rows] == ["0", "1", "2"]
    assert [r.rank for r in result.rows] == [1, 1, 3]


def test_missing_score_not_zero_and_unreviewed_value_cannot_finalize():
    matrix = configuration()
    suppliers = populate(matrix)
    matrix.scores[0].points = None
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.rows[0].score == 750
    assert result.rows[0].scoring_coverage == 0.75
    assert result.rows[0].missing_criteria == ["quality"]
    assert [r.ranking_score for r in result.rows] == [750, 600, 450]
    assert result.comparison_coverage == 0.75
    assert [r.rank for r in result.rows] == [1, 2, 3]
    assert all(r.provisional for r in result.rows)
    matrix.scores[0].points = 0
    matrix.scores[0].confirmed = False
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.rows[0].score == 750
    assert not result.complete


def test_mandatory_exclusion_removes_supplier_but_unknown_keeps_provisional_rank():
    matrix = configuration()
    suppliers = populate(matrix)
    requirement = {"id": "r1", "priority": "Muss"}
    results = [
        {
            "supplier_id": s["id"],
            "requirement_id": "r1",
            "status": status,
            "reviewed_at": "2026-09-12T12:00:00+00:00",
        }
        for s, status in zip(suppliers, ("fulfilled", "fulfilled", "not_fulfilled"))
    ]
    decision = calculate_decision(matrix, suppliers, results, [requirement])
    assert decision.complete
    assert decision.rows[2].eligibility == "excluded" and decision.rows[2].rank is None
    assert decision.rows[1].malus == 0.05
    results[2]["status"] = "not_evidenced"
    decision = calculate_decision(matrix, suppliers, results, [requirement])
    assert decision.rows[2].eligibility == "unclear"
    assert not decision.complete
    assert [r.rank for r in decision.rows] == [1, 2, 3]


@pytest.mark.parametrize("status", ["fulfilled", "not_fulfilled"])
def test_unreviewed_atomic_must_judgment_cannot_decide_final_eligibility(status):
    matrix = configuration()
    suppliers = populate(matrix, (10,))
    requirements = [{"id": "r1", "priority": "Muss"}]
    results = [{"supplier_id": "0", "requirement_id": "r1", "status": status}]
    result = calculate_decision(matrix, suppliers, results, requirements)
    assert result.rows[0].eligibility == "unclear"
    assert result.rows[0].rank == 1 and not result.complete
    assert result.rows[0].provisional
    results[0]["reviewed_at"] = "2026-09-12T12:00:00+00:00"
    reviewed = calculate_decision(matrix, suppliers, results, requirements)
    assert reviewed.rows[0].eligibility == ("eligible" if status == "fulfilled" else "excluded")


def test_saved_manual_must_requirement_keeps_decision_open_before_reanalysis():
    from app.matrix_models import ManualRequirement

    matrix = configuration()
    suppliers = populate(matrix, (10,))
    assert calculate_decision(matrix, suppliers, [], []).complete
    # Saved in the matrix, not yet copied into the requirement list by an analysis.
    matrix.manual_requirements = [
        ManualRequirement(
            id="manual-estop", title="Not-Halt", text="Not-Halt nach EN ISO 13850.", priority="Muss"
        )
    ]
    decision = calculate_decision(matrix, suppliers, [], [])
    assert not decision.complete and decision.rows[0].eligibility == "unclear"
    results = [
        {
            "supplier_id": "0",
            "requirement_id": "manual-estop",
            "status": "fulfilled",
            "reviewed_at": "2026-11-17T12:00:00+00:00",
        }
    ]
    assert calculate_decision(matrix, suppliers, results, []).complete
    matrix.manual_requirements[0].priority = "Soll"
    assert calculate_decision(matrix, suppliers, [], []).complete


def test_manual_must_reviews_and_criteria_without_requirement_links():
    matrix = configuration()
    suppliers = populate(matrix, (10,))
    matrix.mandatory = [MandatoryCriterion(id="must-1", title="Certificate")]
    matrix.criteria[0].must = True
    assert not calculate_decision(matrix, suppliers, [], []).complete
    matrix.mandatory_reviews = [
        MandatoryReview(supplier_id="0", mandatory_id=key, status="fulfilled", confirmed=True)
        for key in ("must-1", "quality")
    ]
    assert calculate_decision(matrix, suppliers, [], []).complete


def test_generated_excel_must_is_not_counted_against_confirmed_manual_review():
    matrix = configuration()
    suppliers = populate(matrix, (10,))
    matrix.mandatory = [MandatoryCriterion(id="must-1", title="Certificate")]
    matrix.mandatory_reviews = [
        MandatoryReview(supplier_id="0", mandatory_id="must-1", status="fulfilled", confirmed=True)
    ]
    requirements = [{"id": "mandatory:must-1", "priority": "Muss"}]
    results = [
        {"supplier_id": "0", "requirement_id": "mandatory:must-1", "status": "not_evidenced"}
    ]
    assert calculate_decision(matrix, suppliers, results, requirements).complete
    requirements.append({"id": "real-reference-must", "priority": "Muss"})
    assert not calculate_decision(matrix, suppliers, results, requirements).complete


def test_explicit_zero_weight_is_not_missing_and_reweighting_reuses_scores():
    matrix = configuration()
    suppliers = populate(matrix)
    matrix.scenarios[0].main = {"quality": 0, "performance": 0.5, "service": 0.25, "supplier": 0.25}
    matrix.scores[0].points = None
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.complete and result.rows[0].score == 1000
    del matrix.scenarios[0].main["quality"]
    with pytest.raises(ValueError, match="vier Hauptgewichte"):
        calculate_decision(matrix, suppliers, [], [])


def test_pairwise_minimum_and_fixed_weights_are_explicit_editable_rules():
    matrix = configuration()
    scenario = matrix.scenarios[0]
    scenario.pairwise_main = {f"{a}|{b}": 3 for i, a in enumerate(GROUPS) for b in GROUPS[i + 1 :]}
    scenario.rules = WeightRules(supplier_min=0.2)
    calculated = weights_from_pairwise(scenario, matrix.criteria)
    assert calculated.main["supplier"] == 0.2
    assert calculated.main["quality"] == pytest.approx(9 / 21 * 0.8)
    assert scenario.main == dict.fromkeys(GROUPS, 0.25)  # original scenario unchanged
    scenario.rules.fixed_main = dict.fromkeys(GROUPS, 0.25)
    assert weights_from_pairwise(scenario, matrix.criteria).main == dict.fromkeys(GROUPS, 0.25)
    scenario.rules = WeightRules()
    assert weights_from_pairwise(scenario, matrix.criteria).main["supplier"] == 0.125


def test_missing_pairwise_and_added_active_criterion_require_new_weights():
    matrix = configuration()
    with pytest.raises(ValueError, match="Paarvergleich"):
        weights_from_pairwise(matrix.scenarios[0], matrix.criteria)
    matrix.criteria.append(
        Criterion(
            id="q2", profile_id="p", position="1.2", group_id="quality", title="New criterion"
        )
    )
    with pytest.raises(ValueError, match="unvollständig"):
        validate_weights(matrix.scenarios[0], matrix.criteria)


def test_technical_rank_uses_points_instead_of_supplier_order():
    matrix = configuration()
    suppliers = populate(matrix, (6, 10, 8))
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.complete
    assert [r.rank for r in result.rows] == [3, 1, 2]
    assert [r.malus for r in result.rows] == pytest.approx([0.05, 0, 0.025])
    assert all(not r.warnings for r in result.rows)


def test_duplicate_scores_are_rejected():
    matrix = configuration()
    suppliers = populate(matrix)
    matrix.scores.append(matrix.scores[0])
    with pytest.raises(ValueError, match="Doppelter Datensatz"):
        calculate_decision(matrix, suppliers, [], [])


def test_partial_scores_compare_only_shared_criteria_without_reweighting():
    matrix = configuration()
    suppliers = populate(matrix, (10, 8))
    matrix.scores[0].points = None
    matrix.scores[5].points = None
    result = calculate_decision(matrix, suppliers, [], [])
    assert [r.score for r in result.rows] == [750, 600]
    assert [r.scoring_coverage for r in result.rows] == [0.75, 0.75]
    assert result.comparison_criterion_ids == ["service", "supplier"]
    assert result.comparison_coverage == 0.5
    assert [r.ranking_score for r in result.rows] == [500, 400]
    assert [r.rank for r in result.rows] == [1, 2]


def test_no_common_scores_keep_partial_totals_without_inventing_comparability():
    matrix = configuration()
    suppliers = populate(matrix, (10, 8))
    for review in matrix.scores:
        if (review.supplier_id, review.criterion_id) not in {("0", "quality"), ("1", "service")}:
            review.points = None
    result = calculate_decision(matrix, suppliers, [], [])
    assert [r.score for r in result.rows] == [250, 200]
    assert [r.scoring_coverage for r in result.rows] == [0.25, 0.25]
    assert result.comparison_coverage == 0
    assert all(r.rank is None and r.ranking_score is None for r in result.rows)


def test_no_scores_are_open_instead_of_zero_and_do_not_hide_other_suppliers():
    matrix = configuration()
    suppliers = populate(matrix)
    for review in matrix.scores:
        if review.supplier_id == "0":
            review.points = None
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.rows[0].score is None and result.rows[0].scoring_coverage == 0
    assert [r.rank for r in result.rows] == [None, 1, 2]
    assert all(r.provisional for r in result.rows)


@pytest.mark.parametrize("status", ["open", "warning", "blocked", "failed"])
def test_processing_issues_warn_without_suppressing_numeric_results(status):
    matrix = configuration()
    suppliers = populate(matrix)
    result = calculate_decision(matrix, suppliers, [], [], processing_issues=[{"status": status}])
    assert not result.complete and result.provisional
    assert [r.score for r in result.rows] == [1000, 800, 600]
    assert [r.rank for r in result.rows] == [1, 2, 3]
    assert result.comparison_coverage == 1
    assert all(r.warnings and r.provisional for r in result.rows)


def test_scoring_warnings_remain_visible_and_provisional_without_removing_points():
    matrix = configuration()
    suppliers = populate(matrix)
    matrix.scores[0].warnings = ["Reaktionszeit ist nicht verbindlich bestätigt."]
    result = calculate_decision(matrix, suppliers, [], [])
    assert result.rows[0].score == 1000 and result.rows[0].rank == 1
    assert not result.complete and result.rows[0].provisional
    assert any("Reaktionszeit" in warning for warning in result.rows[0].warnings)
