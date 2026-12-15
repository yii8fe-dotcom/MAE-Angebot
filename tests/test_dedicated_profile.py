import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_matrix_standard import create_standard_project

from app import dedicated_profiles
from app.decision import calculate_decision, validate_weights
from app.matrix_models import GROUPS, MandatoryReview, StandardSnapshot
from app.matrix_standard import STANDARD_FILE, bundled_template, standard_configuration
from app.store import ProjectStore

PROFILE = "cgp-13-blechmantel"
NAME = "V9_Assembly technology with Supplier Evaluation - Blechmantel"
PRUEFSTATION_PROFILE = "cgp-13-pruefstation"
MANDATORY = [
    (
        "mandatory_iso_certification",
        "Certification according to ISO 9001 and ISO 14001, or equivalent",
    ),
    ("mandatory_ce_conformity", "CE-conformant construction of the machines"),
    ("mandatory_requirement_specification", "Confirmation of the requirement specification"),
    ("mandatory_delivery_schedule", "Delivery schedule of forecasted demand can be met"),
    (
        "mandatory_strategic_projects",
        "No negative impact on the implementation of strategic projects",
    ),
    ("mandatory_payment_conditions", "Compliance with the required payment conditions"),
]


def _definition(profile_id):
    profiles = json.loads(dedicated_profiles.DEDICATED_FILE.read_text(encoding="utf-8"))["profiles"]
    return next(p for p in profiles if p["id"] == profile_id)


def definition():
    return _definition(PROFILE)


def profile():
    return next(p for p in bundled_template().profiles if p.id == PROFILE)


def pruefstation_definition():
    return _definition(PRUEFSTATION_PROFILE)


def test_pruefstation_is_selectable_and_loads_its_complete_standard(client):
    expected_criteria = [
        ("1.1", "Qualität des Stations- und Prozesskonzepts", "", "18.75"),
        ("1.2", "Qualität des Layouts", "", "11.60714286"),
        ("1.3", "Bedienereinfluss", "", "11.60714286"),
        (
            "1.4",
            "Störungserkennung, Störungsvermeidung und Überwachung des Messprozesses",
            "",
            "15.17857143",
        ),
        ("1.5", "Robustheit gegenüber Umgebungsbedingungen", "", "11.60714286"),
        ("1.6", "Messgenauigkeit", "", "16.96428571"),
        ("1.7", "Kalibrierkonzept", "", "6.25"),
        ("1.8", "Emissionen", "", "8.03571428"),
        (
            "2.1",
            "Technische Verfügbarkeit",
            "OEE (Ev. + Perf.), Kurz- und Langzeitverluste.",
            "9.41176471",
        ),
        ("2.2", "Umrüstzeit", "", "16.47058824"),
        ("2.3", "Energieeffizienz", "", "9.41176471"),
        ("2.4", "Reinigungszyklus und Reinigungszeiten", "", "11.76470588"),
        ("2.5", "Testabbruchverluste", "", "11.76470588"),
        (
            "2.6",
            "Prüfkonzept",
            "Ausrüstung, Prozessüberwachung, Adapter und Dichtungen.",
            "21.17647058",
        ),
        (
            "2.7",
            "Tankzuführung",
            "automatisiertes Handhabungskonzept, Robustheit, Größe und Einstellbarkeit.",
            "20",
        ),
        ("3.1", "Deutschsprachiger Service vor Ort und am Telefon", "", "20.83333333"),
        ("3.2", "Produktionsunterstützung nach SOP", "", "29.16666667"),
        ("3.3", "Ergonomie für Bedienung und Instandhaltung", "", "29.16666667"),
        ("3.4", "Konzept für den Prüfmedienwechsel", "", "20.83333333"),
        ("4.1", "Erfahrung in der Robotik", "", "15"),
        ("4.2", "Erfahrung mit dem Lieferanten", "", "8.33333333"),
        ("4.3", "Know-how, Projekteignung und Qualität", "", "21.66666667"),
        ("4.4", "Preis-/Kostenergebnis und Vertragssituation", "", "21.66666667"),
        (
            "4.5",
            "Kommunikation und bisherige Leistung des Lieferanten",
            "",
            "15",
        ),
        (
            "4.6",
            "Engagement im Angebotsverfahren und Verbindlichkeit für das Projekt",
            "",
            "18.33333333",
        ),
    ]
    groups = {
        "quality": "34.28571429",
        "performance": "26.66666667",
        "service": "19.04761904",
        "supplier": "20",
    }

    catalogue = client.get("/api/matrix/standard").json()
    entry = next(p for p in catalogue["profiles"] if p["id"] == PRUEFSTATION_PROFILE)
    assert entry["name"] == "Prüfstation"
    assert len(entry["criteria"]) == 25
    assert [(c["position"], c["title"], c["explanation"]) for c in entry["criteria"]] == [
        criterion[:3] for criterion in expected_criteria
    ]
    assert [c["id"] for c in entry["criteria"]] == [
        f"{PRUEFSTATION_PROFILE}:{position}" for position, *_ in expected_criteria
    ]
    assert all(c["active"] for c in entry["criteria"])
    assert all(c["id"] in entry["weights"]["sub"] for c in entry["criteria"])

    definition_groups = pruefstation_definition()["groups"]
    for group, expected_weight in groups.items():
        assert definition_groups[group]["weight"] == expected_weight
        assert entry["weights"]["main"][group] == pytest.approx(
            float(Decimal(expected_weight) / 100)
        )
        group_number = GROUPS.index(group) + 1
        expected_group = [
            item for item in expected_criteria if item[0].startswith(f"{group_number}.")
        ]
        for criterion, expected in zip(
            definition_groups[group]["criteria"], expected_group, strict=True
        ):
            assert criterion["position"] == expected[0]
            assert criterion["weight"] == expected[3]
            assert entry["weights"]["sub"][
                f"{PRUEFSTATION_PROFILE}:{expected[0]}"
            ] == pytest.approx(float(Decimal(expected[3]) / 100))

    created = create_standard_project(client, PRUEFSTATION_PROFILE)
    assert created.status_code == 200, created.text
    assert created.json()["matrix"]["criteria"] == entry["criteria"]
    assert created.json()["matrix"]["scenarios"][0] == entry["weights"]
    assert created.json()["matrix"]["mandatory"] == []


def test_main_group_weights_total_exactly_one_hundred_percent():
    groups = definition()["groups"]
    assert {g: groups[g]["weight"] for g in GROUPS} == {
        "quality": "37.5",
        "performance": "29.16666667",
        "service": "12.5",
        "supplier": "20.83333333",
    }
    assert sum(Decimal(groups[g]["weight"]) for g in GROUPS) == Decimal(100)
    main = profile().weights.main
    assert sum(main.values()) == pytest.approx(1, abs=1e-12)


def test_subcriteria_weights_total_exactly_one_hundred_percent_per_group():
    groups = definition()["groups"]
    for group in GROUPS:
        assert sum(Decimal(c["weight"]) for c in groups[group]["criteria"]) == Decimal(100)
    template_profile = profile()
    for group in GROUPS:
        ids = [c.id for c in template_profile.criteria if c.group_id == group]
        assert sum(template_profile.weights.sub[i] for i in ids) == pytest.approx(1, abs=1e-12)
    validate_weights(template_profile.weights, template_profile.criteria)


def test_criteria_have_stable_keys_exact_texts_and_no_inferred_descriptions():
    criteria = profile().criteria
    assert [c.key for c in criteria] == [
        "quality_decoiler_straightener_feeder",
        "quality_laser_cutting",
        "quality_dmc_marking",
        "quality_bending_station",
        "quality_seaming_station",
        "quality_embossing_station",
        "quality_layout_transfer_outbound",
        "performance_availability",
        "performance_cycle_time",
        "performance_changeover_time",
        "performance_ebhp_standard_components",
        "service_ergonomics",
        "service_support_after_sop_rsa",
        "service_german_language",
        "supplier_outer_jacket_experience",
        "supplier_proposed_line_solution",
        "supplier_rfq_engagement",
        "supplier_project_timeline",
    ]
    by_key = {c.key: c for c in criteria}
    for key in (
        "quality_laser_cutting",
        "quality_dmc_marking",
        "quality_bending_station",
        "quality_seaming_station",
        "quality_embossing_station",
        "quality_layout_transfer_outbound",
        "performance_cycle_time",
    ):
        assert by_key[key].explanation == "" and by_key[key].example == ""
    assert by_key["quality_decoiler_straightener_feeder"].explanation == (
        "Accuracy / Capability / Stability / Repeatability"
    )
    assert all(c.active and not c.must and c.source == [] for c in criteria)
    assert "Not stated in the quotation." in by_key["performance_cycle_time"].rubric


def test_mandatory_requirements_are_unweighted_separate_gates():
    template_profile = profile()
    assert [(m.key, m.title) for m in template_profile.mandatory] == MANDATORY
    scenario_keys = set(template_profile.weights.sub)
    assert not scenario_keys & {m.id for m in template_profile.mandatory}
    assert not {m.title for m in template_profile.mandatory} & {
        c.title for c in template_profile.criteria
    }
    forbidden = ("participate in the competition", "şu anki durum")
    assert not any(text in m.title for m in template_profile.mandatory for text in forbidden)


def test_mandatory_status_accepts_only_the_three_assessments_and_stays_visible():
    for status in ("fulfilled", "not_fulfilled", "not_evidenced"):
        assert MandatoryReview(supplier_id="s", mandatory_id="m", status=status).status == status
    with pytest.raises(ValidationError):
        MandatoryReview(supplier_id="s", mandatory_id="m", status="partial")
    matrix = standard_configuration(bundled_template(), _snapshot(), PROFILE)
    suppliers = [SimpleNamespace(id="a", name="A"), SimpleNamespace(id="b", name="B")]
    gate = matrix.mandatory[0]
    matrix.mandatory_reviews = [
        MandatoryReview(
            supplier_id="a", mandatory_id=gate.id, status="not_evidenced", confirmed=True
        ),
        MandatoryReview(
            supplier_id="b", mandatory_id=gate.id, status="not_fulfilled", confirmed=True
        ),
    ]
    summary = calculate_decision(matrix, suppliers, [], [])
    rows = {r.supplier_id: r for r in summary.rows}
    assert any("nicht ausdrücklich bestätigt" in w for w in rows["a"].warnings)
    assert rows["b"].eligibility == "excluded"
    assert all(not c.points for c in rows["a"].contributions)


def _snapshot():
    return StandardSnapshot(template_sha256=bundled_template().sha256)


def test_template_loads_and_saves_through_the_project_store(client, tmp_path):
    catalogue = client.get("/api/matrix/standard").json()
    entry = next(p for p in catalogue["profiles"] if p["id"] == PROFILE)
    assert entry["name"] == NAME
    response = create_standard_project(client, PROFILE)
    assert response.status_code == 200, response.text
    project = response.json()
    matrix = project["matrix"]
    assert matrix["profile_id"] == PROFILE
    assert matrix["criteria"] == entry["criteria"] and len(matrix["criteria"]) == 18
    assert [m["id"] for m in matrix["mandatory"]] == [key for key, _ in MANDATORY]
    assert matrix["scenarios"][0] == entry["weights"]
    # No supplier scores or judgments are carried over into a new comparison.
    assert matrix["scores"] == [] and matrix["mandatory_reviews"] == [] and project["results"] == []
    reloaded = client.get(f"/api/projects/{project['id']}").json()
    assert reloaded["matrix"] == matrix
    store = ProjectStore(tmp_path)
    saved = store.get(project["id"])
    store.save(saved)
    assert ProjectStore(tmp_path).get(project["id"]).matrix == saved.matrix


def test_global_v9_profile_and_other_profiles_stay_unchanged(client):
    template = bundled_template()
    base = next(p for p in template.profiles if p.id == "cgp-13")
    assert base.name == "V9_Assembly Technology with Supplier Evaluation"
    assert base.weights is None and base.mandatory is None and base.base_profile_id is None
    raw = json.loads(STANDARD_FILE.read_text(encoding="utf-8"))
    original = next(p for p in raw["profiles"] if p["id"] == "cgp-13")
    assert [c.model_dump(exclude={"key"}) for c in base.criteria] == [
        {**c, "rubric_default_version": None} for c in original["criteria"]
    ]
    assert all(c.key == "" for c in base.criteria)
    assert len([p for p in template.profiles if p.base_profile_id is None]) == 13
    original = create_standard_project(client, "cgp-13").json()["matrix"]
    assert original["profile_id"] == "cgp-13" and len(original["criteria"]) == len(base.criteria)
    assert [m["id"] for m in original["mandatory"]] == [m.id for m in template.mandatory]
    dedicated = create_standard_project(client, PROFILE).json()["matrix"]
    assert dedicated["scenarios"][0]["id"] != original["scenarios"][0]["id"]


@pytest.mark.parametrize("break_at", ["main", "sub", "duplicate_key"])
def test_invalid_profile_definitions_are_rejected(tmp_path, monkeypatch, break_at):
    data = {"schema_version": 1, "profiles": [definition()]}
    entry = data["profiles"][0]
    if break_at == "main":
        entry["groups"]["quality"]["weight"] = "37.50000001"
    elif break_at == "sub":
        entry["groups"]["service"]["criteria"][0]["weight"] = "50.00000001"
    else:
        entry["groups"]["service"]["criteria"][1]["key"] = "service_ergonomics"
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(dedicated_profiles, "DEDICATED_FILE", path)
    with pytest.raises(ValueError):
        dedicated_profiles.dedicated_profiles(
            [p for p in bundled_template().profiles if p.base_profile_id is None]
        )
