import json

import pytest

from app.adapters.outbound.persistence import dedicated_profiles
from app.adapters.outbound.persistence.matrix_standard import bundled_template


def test_dedicated_profiles_have_independent_weights_and_mandatory_gates():
    profiles = {profile.id: profile for profile in bundled_template().profiles}
    base_profiles = [profile for profile in profiles.values() if profile.base_profile_id is None]
    pruefstation = profiles["cgp-13-pruefstation"]
    blechmantel = profiles["cgp-13-blechmantel"]

    assert len(base_profiles) == 13
    assert len(pruefstation.criteria) == 25
    assert pruefstation.mandatory == []
    assert pruefstation.weights.main == pytest.approx(
        {
            "quality": 0.3428571429,
            "performance": 0.2666666667,
            "service": 0.1904761904,
            "supplier": 0.2,
        }
    )
    assert len(blechmantel.criteria) == 18
    assert len(blechmantel.mandatory) == 6
    assert blechmantel.criteria[0].key == "quality_decoiler_straightener_feeder"
    assert blechmantel.criteria[0].id == "cgp-13-blechmantel:quality_decoiler_straightener_feeder"
    assert blechmantel.mandatory[0].id == "mandatory_iso_certification"
    assert all(profile.weights is None and profile.mandatory is None for profile in base_profiles)


@pytest.mark.parametrize("break_at", ["main", "sub", "duplicate_key"])
def test_invalid_profile_definitions_are_rejected(tmp_path, monkeypatch, break_at):
    data = json.loads(dedicated_profiles.DEDICATED_FILE.read_text(encoding="utf-8"))
    entry = data["profiles"][1]
    if break_at == "main":
        entry["groups"]["quality"]["weight"] = "37.50000001"
    elif break_at == "sub":
        entry["groups"]["service"]["criteria"][0]["weight"] = "50.00000001"
    else:
        entry["groups"]["service"]["criteria"][1]["key"] = "service_ergonomics"
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(dedicated_profiles, "DEDICATED_FILE", path)
    base_profiles = [
        profile for profile in bundled_template().profiles if profile.base_profile_id is None
    ]

    with pytest.raises(ValueError):
        dedicated_profiles.dedicated_profiles(base_profiles)
