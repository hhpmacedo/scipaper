"""Tests for optional, expiring editorial steering."""

from datetime import date

from scipaper.curate.steering import SteeringConfig, load_steering


def test_missing_steering_file_returns_inactive(tmp_path):
    cfg = load_steering(tmp_path / "missing.yaml")
    assert isinstance(cfg, SteeringConfig)
    assert cfg.active is False
    assert cfg.expired is False
    assert cfg.to_prompt_block() == ""


def test_active_steering_loads_directives(tmp_path):
    path = tmp_path / "steering.yaml"
    path.write_text(
        'valid_until: "2026-12-31"\n'
        "watch:\n"
        '  - "world models"\n'
        "mute:\n"
        '  - "RAG wrappers"\n'
        'notes: "Prefer robotics demos"\n'
    )
    cfg = load_steering(path, today=date(2026, 11, 30))
    assert cfg.active is True
    assert cfg.expired is False
    assert cfg.watch == ["world models"]
    assert cfg.mute == ["RAG wrappers"]
    assert cfg.notes == "Prefer robotics demos"
    block = cfg.to_prompt_block()
    assert "world models" in block
    assert "RAG wrappers" in block
    assert "Prefer robotics demos" in block


def test_expired_steering_is_ignored(tmp_path):
    path = tmp_path / "steering.yaml"
    path.write_text(
        'valid_until: "2026-11-01"\n'
        "watch:\n"
        '  - "old topic"\n'
    )
    cfg = load_steering(path, today=date(2026, 11, 30))
    assert cfg.expired is True
    assert cfg.active is False
    assert cfg.watch == []
    assert cfg.to_prompt_block() == ""


def test_empty_steering_lists_are_inactive(tmp_path):
    path = tmp_path / "steering.yaml"
    path.write_text("valid_until: null\nwatch: []\nmute: []\nnotes: ''\n")
    cfg = load_steering(path, today=date(2026, 11, 30))
    assert cfg.active is False
    assert cfg.to_prompt_block() == ""


def test_malformed_steering_degrades_gracefully(tmp_path):
    path = tmp_path / "steering.yaml"
    path.write_text("::: [not valid yaml")
    cfg = load_steering(path)
    assert cfg.active is False
