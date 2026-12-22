"""Tests for Anthropic provider fragment family-tracking defaults."""

from pathlib import Path

import pytest
import yaml

from amplifier_foundation.spawn_utils import (
    ProviderPreference,
    apply_provider_preferences_with_resolution,
)

REPO_ROOT = Path(__file__).parent.parent


def _load_provider_fragment(name: str) -> dict:
    path = REPO_ROOT / "providers" / name
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data["providers"][0]


def test_anthropic_opus_yaml_tracks_latest_family():
    """providers/anthropic-opus.yaml must use the version-agnostic claude-opus-* pattern."""
    provider = _load_provider_fragment("anthropic-opus.yaml")
    assert provider["module"] == "provider-anthropic"
    assert provider["config"]["default_model"] == "claude-opus-*"


def test_anthropic_sonnet_yaml_tracks_latest_family():
    """providers/anthropic-sonnet.yaml must use the version-agnostic claude-sonnet-* pattern."""
    provider = _load_provider_fragment("anthropic-sonnet.yaml")
    assert provider["module"] == "provider-anthropic"
    assert provider["config"]["default_model"] == "claude-sonnet-*"


@pytest.mark.asyncio
async def test_named_family_fragments_disambiguate_concrete_model_hint():
    """Concrete Opus hint selects the Opus fragment instance even when Sonnet is listed first."""
    sonnet = {**_load_provider_fragment("anthropic-sonnet.yaml"), "id": "anthropic-sonnet"}
    opus = {**_load_provider_fragment("anthropic-opus.yaml"), "id": "anthropic-opus"}
    mount_plan = {"providers": [sonnet, opus]}

    updated = await apply_provider_preferences_with_resolution(
        mount_plan,
        [ProviderPreference(provider="anthropic", model="claude-opus-5-6", config={"reasoning_effort": "high"})],
        coordinator=None,
    )
    by_id = {p["id"]: p for p in updated["providers"]}
    assert by_id["anthropic-opus"]["config"]["priority"] == 0
    assert by_id["anthropic-opus"]["config"]["default_model"] == "claude-opus-5-6"
    assert by_id["anthropic-opus"]["config"]["reasoning_effort"] == "high"
    assert by_id["anthropic-sonnet"]["config"]["default_model"] == "claude-sonnet-*"


@pytest.mark.asyncio
async def test_named_family_fragments_preserve_matching_track_without_coordinator():
    """Matching glob preference preserves the Opus instance and config when no catalog is available."""
    sonnet = {**_load_provider_fragment("anthropic-sonnet.yaml"), "id": "anthropic-sonnet"}
    opus = {**_load_provider_fragment("anthropic-opus.yaml"), "id": "anthropic-opus"}
    mount_plan = {"providers": [sonnet, opus]}
    diagnostics = []

    updated = await apply_provider_preferences_with_resolution(
        mount_plan,
        [ProviderPreference(provider="anthropic", model="claude-opus-*", config={"reasoning_effort": "high"})],
        coordinator=None,
        diagnostics=diagnostics,
    )
    by_id = {p["id"]: p for p in updated["providers"]}
    assert by_id["anthropic-opus"]["config"]["priority"] == 0
    assert by_id["anthropic-opus"]["config"]["default_model"] == "claude-opus-*"
    assert by_id["anthropic-opus"]["config"]["reasoning_effort"] == "high"
    assert by_id["anthropic-sonnet"]["config"]["default_model"] == "claude-sonnet-*"
    # Diagnostics remain honest: wildcard was not reported as a resolved concrete ID.
    assert diagnostics and diagnostics[0].status == "catalog_unavailable"
    assert diagnostics[0].resolved_model is None


@pytest.mark.asyncio
async def test_nonmatching_glob_preference_still_does_not_overwrite_without_coordinator():
    """Unmatched glob (e.g. haiku) against Sonnet/Opus fragments stays catalog_unavailable."""
    sonnet = {**_load_provider_fragment("anthropic-sonnet.yaml"), "id": "anthropic-sonnet"}
    mount_plan = {"providers": [sonnet]}
    diagnostics = []

    updated = await apply_provider_preferences_with_resolution(
        mount_plan,
        [ProviderPreference(provider="anthropic", model="claude-haiku-*", config={"reasoning_effort": "low"})],
        coordinator=None,
        diagnostics=diagnostics,
    )
    assert updated["providers"][0]["config"]["default_model"] == "claude-sonnet-*"
    assert "reasoning_effort" not in updated["providers"][0]["config"]
    assert diagnostics and diagnostics[0].status == "catalog_unavailable"
