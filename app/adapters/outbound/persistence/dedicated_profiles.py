"""Load dedicated copies of bundled machine profiles from the resource directory."""

import json
import re
from decimal import Decimal

from app.domain.decision import validate_weights
from app.domain.matrix_models import (
    GROUPS,
    Criterion,
    MandatoryCriterion,
    MaterialProfile,
    WeightRules,
    WeightScenario,
)
from app.domain.scoring_defaults import DEFAULT_SCORING_RUBRIC
from app.infrastructure.paths import resource_root

DEDICATED_FILE = resource_root() / "resources" / "dedicated-profiles.json"
HUNDRED = Decimal(100)


def _percent(text):
    value = Decimal(text)
    if not value.is_finite() or not 0 <= value <= HUNDRED:
        raise ValueError(f"Ungültiges Gewicht: {text}")
    return value


def _fraction(value):
    return float(value / HUNDRED)


def _build(entry, base):
    profile_id = entry["id"]
    groups = entry["groups"]
    if set(groups) != set(GROUPS):
        raise ValueError(f"{profile_id}: Alle vier Hauptgruppen müssen definiert sein.")
    main = {group: _percent(groups[group]["weight"]) for group in GROUPS}
    if sum(main.values()) != HUNDRED:
        raise ValueError(f"{profile_id}: Hauptgewichte ergeben nicht genau 100 %.")
    missing = entry.get("missing_evidence_text", "")
    rubric = DEFAULT_SCORING_RUBRIC + (
        f'\nIf the quotation contains no evidence for this criterion, state: "{missing}" '
        "Missing evidence is never confirmed compliance."
        if missing
        else ""
    )
    criteria, sub = [], {}
    for number, group in enumerate(GROUPS, 1):
        weights = []
        for item in groups[group]["criteria"]:
            if not re.fullmatch(rf"{number}\.\d+", item["position"]):
                raise ValueError(
                    f"{profile_id}: Position {item['position']} passt nicht zu {group}."
                )
            weight = _percent(item["weight"])
            weights.append(weight)
            criterion = Criterion(
                id=f"{profile_id}:{item['key']}",
                key=item["key"],
                profile_id=profile_id,
                position=item["position"],
                group_id=group,
                title=item["title"],
                explanation=item["description"],
                rubric=rubric,
            )
            criteria.append(criterion)
            sub[criterion.id] = _fraction(weight)
        if sum(weights) != HUNDRED:
            raise ValueError(f"{profile_id}: Untergewichte von {group} ergeben nicht genau 100 %.")
    keys = [criterion.key for criterion in criteria]
    positions = [criterion.position for criterion in criteria]
    if len(set(keys)) != len(keys) or len(set(positions)) != len(positions):
        raise ValueError(f"{profile_id}: Schlüssel und Positionen müssen eindeutig sein.")
    mandatory = [
        MandatoryCriterion(id=item["key"], key=item["key"], title=item["title"])
        for item in entry["mandatory"]
    ]
    if len({item.id for item in mandatory}) != len(mandatory):
        raise ValueError(f"{profile_id}: Muss-Schlüssel müssen eindeutig sein.")
    scenario = WeightScenario(
        id=f"{profile_id}-weights",
        name="Standardgewichtung",
        main={group: _fraction(main[group]) for group in GROUPS},
        sub=sub,
        mode="direct",
        rules=WeightRules(supplier_min=0.2),
    )
    validate_weights(scenario, criteria)
    return MaterialProfile(
        id=profile_id,
        name=entry["name"],
        index=base.index,
        criteria=criteria,
        base_profile_id=base.id,
        weights=scenario,
        mandatory=mandatory,
    )


def dedicated_profiles(base_profiles):
    data = json.loads(DEDICATED_FILE.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError("Unbekannte Version der Profildefinitionen.")
    by_id = {profile.id: profile for profile in base_profiles}
    profiles = []
    for entry in data["profiles"]:
        base = by_id.get(entry["base_profile_id"])
        if base is None or entry["id"] in by_id:
            raise ValueError(f"Ungültiges Basisprofil für {entry['id']}.")
        profiles.append(_build(entry, base))
    return profiles
