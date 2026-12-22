"""Tests for Anthropic provider fragment family-tracking defaults."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).parent.parent


def test_anthropic_opus_yaml_tracks_latest_family():
    """providers/anthropic-opus.yaml must use the version-agnostic claude-opus-* pattern."""
    path = REPO_ROOT / "providers" / "anthropic-opus.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    provider = data["providers"][0]
    assert provider["module"] == "provider-anthropic"
    assert provider["config"]["default_model"] == "claude-opus-*"


def test_anthropic_sonnet_yaml_tracks_latest_family():
    """providers/anthropic-sonnet.yaml must use the version-agnostic claude-sonnet-* pattern."""
    path = REPO_ROOT / "providers" / "anthropic-sonnet.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    provider = data["providers"][0]
    assert provider["module"] == "provider-anthropic"
    assert provider["config"]["default_model"] == "claude-sonnet-*"
