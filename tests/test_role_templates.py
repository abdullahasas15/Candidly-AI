import json
from pathlib import Path
import pytest

SEEDS_DIR = Path(__file__).resolve().parent.parent / "backend" / "app" / "seeds" / "role_templates"


def test_intern_templates_exist_and_are_valid():
    sde_intern_path = SEEDS_DIR / "sde_intern.v1.json"
    ai_intern_path = SEEDS_DIR / "ai_intern.v1.json"

    assert sde_intern_path.exists(), "sde_intern.v1.json must exist"
    assert ai_intern_path.exists(), "ai_intern.v1.json must exist"

    with open(sde_intern_path, "r", encoding="utf-8") as f:
        sde_data = json.load(f)

    assert sde_data["role_key"] == "sde_intern"
    assert "Intern" in sde_data["display_name"]
    assert len(sde_data["skills"]) >= 5
    for skill in sde_data["skills"]:
        assert all(f"rubric_l{level}" in skill for level in range(1, 6))

    # Check weights sum to 100 in seniority profile
    entry_profile = sde_data.get("seniority_profiles", {}).get("entry", {})
    weights_sum = sum(v.get("weight", 0) for v in entry_profile.values() if v.get("included", True))
    assert abs(weights_sum - 100.0) < 0.1, f"sde_intern weights sum must be 100%, got {weights_sum}"

    with open(ai_intern_path, "r", encoding="utf-8") as f:
        ai_data = json.load(f)

    assert ai_data["role_key"] == "ai_intern"
    assert "Intern" in ai_data["display_name"]
    assert len(ai_data["skills"]) >= 5
    for skill in ai_data["skills"]:
        assert all(f"rubric_l{level}" in skill for level in range(1, 6))

    ai_entry_profile = ai_data.get("seniority_profiles", {}).get("entry", {})
    ai_weights_sum = sum(v.get("weight", 0) for v in ai_entry_profile.values() if v.get("included", True))
    assert abs(ai_weights_sum - 100.0) < 0.1, f"ai_intern weights sum must be 100%, got {ai_weights_sum}"
