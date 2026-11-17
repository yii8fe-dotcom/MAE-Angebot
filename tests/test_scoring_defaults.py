import pytest

from app.matrix_import import create_configuration
from app.matrix_models import (
    Criterion,
    ManualRequirement,
    MatrixConfiguration,
    ProfileAdditions,
    StandardSnapshot,
)
from app.matrix_standard import MatrixStandardStore, bundled_template, standard_configuration
from app.scoring_defaults import (
    BEST_TEN_RUBRIC_VERSION,
    BEST_TEN_SCORING_RUBRIC,
    DEFAULT_RUBRIC_VERSION,
    DEFAULT_SCORING_RUBRIC,
    LEGACY_RUBRIC_VERSION,
    LEGACY_SCORING_RUBRIC,
    fill_missing_rubrics,
    normalize_rubric_provenance,
    upgrade_default_rubrics,
)


@pytest.mark.parametrize("profile_id", [f"cgp-{index:02d}" for index in range(1, 14)])
def test_new_profile_has_editable_defaults_without_changing_template_sources(profile_id):
    template = bundled_template()
    before = template.model_dump()
    configuration = create_configuration(template, profile_id)

    assert configuration.criteria
    assert all(c.rubric == DEFAULT_SCORING_RUBRIC for c in configuration.criteria)
    assert all(c.rubric_default_version == DEFAULT_RUBRIC_VERSION for c in configuration.criteria)
    originals = (
        template.current_criteria
        if profile_id == template.selected_profile_id
        else next(p.criteria for p in template.profiles if p.id == profile_id)
    )
    for actual, original in zip(configuration.criteria, originals, strict=True):
        assert actual.model_dump(exclude={"rubric", "rubric_default_version"}) == (
            original.model_dump(exclude={"rubric", "rubric_default_version"})
        )
    assert configuration.template.model_dump() == before
    configuration.criteria[0].rubric = "A project-specific rule."
    assert template.model_dump() == before
    assert bundled_template().model_dump() == before


def test_fill_is_idempotent_and_preserves_custom_rules_and_all_other_fields():
    criteria = bundled_template().current_criteria[:3]
    criteria[0].rubric = "Use the documented warranty period to compare suppliers."
    criteria[1].rubric = " \n\t "
    criteria[2].rubric = ""
    criteria[1].requirement_ids = ["ref-001", "ref-002"]
    before = [c.model_dump(exclude={"rubric", "rubric_default_version"}) for c in criteria]
    custom = criteria[0].model_dump()

    assert fill_missing_rubrics(criteria) == [criteria[1].id, criteria[2].id]
    assert fill_missing_rubrics(criteria) == []
    assert criteria[0].model_dump() == custom
    assert [c.model_dump(exclude={"rubric", "rubric_default_version"}) for c in criteria] == before
    assert all(c.rubric_default_version == DEFAULT_RUBRIC_VERSION for c in criteria[1:])


def test_creation_preserves_existing_custom_rule_and_clears_incorrect_provenance():
    template = bundled_template()
    template.current_criteria[0].rubric = "Compare the documented maintenance intervals."
    template.current_criteria[0].rubric_default_version = DEFAULT_RUBRIC_VERSION
    before = template.model_dump()

    configuration = create_configuration(template)

    assert configuration.criteria[0].rubric == template.current_criteria[0].rubric
    assert configuration.criteria[0].rubric_default_version is None
    assert configuration.template.model_dump() == before
    assert template.model_dump() == before


def test_standard_additions_receive_defaults_without_changing_saved_snapshot():
    template = bundled_template()
    snapshot = StandardSnapshot(template_sha256=template.sha256)
    base = create_configuration(template)
    added = base.criteria[0].model_copy(deep=True)
    added.id = "custom-service"
    added.title = "Additional support criterion"
    added.source = []
    added.rubric = " "
    added.rubric_default_version = None
    weights = base.scenarios[0].model_copy(deep=True)
    members = [c for c in [*base.criteria, added] if c.active and c.group_id == added.group_id]
    weights.mode = "direct"
    weights.sub.update({c.id: 1 / len(members) for c in members})
    snapshot.additions[base.profile_id] = ProfileAdditions(criteria=[added], weights=weights)
    before = snapshot.model_dump()

    configuration = standard_configuration(template, snapshot, base.profile_id)

    inherited = configuration.criteria[-1]
    assert inherited.id == added.id
    assert inherited.rubric == DEFAULT_SCORING_RUBRIC
    assert inherited.rubric_default_version == DEFAULT_RUBRIC_VERSION
    assert inherited.source == []
    assert snapshot.model_dump() == before
    assert configuration.standard_snapshot.model_dump() == before


def test_default_provenance_tracks_edits_and_restoration_without_overwriting_text():
    criteria = create_configuration(bundled_template()).criteria[:3]
    criteria[0].rubric += " Compare documented availability first."
    criteria[1].rubric = ""
    criteria[2].rubric_default_version = None
    text_before = [c.rubric for c in criteria]

    normalize_rubric_provenance(criteria)

    assert [c.rubric for c in criteria] == text_before
    assert [c.rubric_default_version for c in criteria] == [None, None, DEFAULT_RUBRIC_VERSION]


def test_reading_legacy_configuration_does_not_fill_or_change_saved_rules():
    data = create_configuration(bundled_template()).model_dump()
    for criterion in data["criteria"]:
        criterion["rubric"] = ""
        criterion.pop("rubric_default_version")

    restored = MatrixConfiguration.model_validate(data)

    assert all(c.rubric == "" and c.rubric_default_version is None for c in restored.criteria)
    assert Criterion.model_validate(data["criteria"][0]).rubric_default_version is None


def test_standard_promotion_allows_project_rubric_edits_and_provenance_changes(tmp_path):
    store = MatrixStandardStore(tmp_path)
    matrix = store.configuration("cgp-01", 1)
    matrix.criteria[0].rubric = "Compare documented support availability."
    normalize_rubric_provenance(matrix.criteria)
    matrix.manual_requirements.append(
        ManualRequirement(
            id="manual-support", title="Support", text="Document support availability."
        )
    )

    preview = store.preview(matrix)

    assert [item.id for item in preview["requirements"]] == ["manual-support"]
    assert preview["criteria"] == []


@pytest.mark.parametrize(
    "rubric,version",
    [
        (LEGACY_SCORING_RUBRIC, None),
        (LEGACY_SCORING_RUBRIC, LEGACY_RUBRIC_VERSION),
        (BEST_TEN_SCORING_RUBRIC, None),
        (BEST_TEN_SCORING_RUBRIC, BEST_TEN_RUBRIC_VERSION),
    ],
)
def test_unchanged_known_legacy_rule_upgrades_without_mutating_other_criterion_fields(
    rubric, version
):
    criterion = create_configuration(bundled_template()).criteria[0]
    criterion.rubric = rubric
    criterion.rubric_default_version = version
    before = criterion.model_dump(exclude={"rubric", "rubric_default_version"})

    assert upgrade_default_rubrics([criterion]) == [criterion.id]
    assert criterion.rubric == DEFAULT_SCORING_RUBRIC
    assert criterion.rubric_default_version == DEFAULT_RUBRIC_VERSION
    assert criterion.model_dump(exclude={"rubric", "rubric_default_version"}) == before
    assert upgrade_default_rubrics([criterion]) == []


@pytest.mark.parametrize(
    "rubric, version",
    [
        (LEGACY_SCORING_RUBRIC + " Use confirmed on-site response times.", LEGACY_RUBRIC_VERSION),
        (LEGACY_SCORING_RUBRIC + " ", LEGACY_RUBRIC_VERSION),
        ("Use a project-specific comparison rule.", LEGACY_RUBRIC_VERSION),
        (LEGACY_SCORING_RUBRIC, "user-authored-rule"),
        (DEFAULT_SCORING_RUBRIC, DEFAULT_RUBRIC_VERSION),
        ("", None),
    ],
)
def test_legacy_upgrade_preserves_custom_unknown_and_already_current_rules(rubric, version):
    criterion = create_configuration(bundled_template()).criteria[0]
    criterion.rubric = rubric
    criterion.rubric_default_version = version
    before = criterion.model_dump()

    assert upgrade_default_rubrics([criterion]) == []
    assert criterion.model_dump() == before


def test_reading_legacy_application_rule_does_not_silently_upgrade_it():
    data = create_configuration(bundled_template()).model_dump()
    data["criteria"][0]["rubric"] = LEGACY_SCORING_RUBRIC
    data["criteria"][0]["rubric_default_version"] = LEGACY_RUBRIC_VERSION
    restored = MatrixConfiguration.model_validate(data)
    assert restored.criteria[0].rubric == LEGACY_SCORING_RUBRIC
    assert restored.criteria[0].rubric_default_version == LEGACY_RUBRIC_VERSION
