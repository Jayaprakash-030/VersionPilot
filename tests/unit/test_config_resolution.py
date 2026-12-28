from versionpilot.core.risk_scoring import load_scoring_config


def test_default_config_loads_from_another_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = load_scoring_config()
    assert config.version == "scoring_v1"
    assert set(config.weights) == {"activity", "dependency", "security"}


def test_explicit_path_still_wins(tmp_path):
    custom = tmp_path / "custom.yaml"
    custom.write_text(
        "version: custom_v9\n"
        "weights:\n  activity: 0.5\n  dependency: 0.25\n  security: 0.25\n",
        encoding="utf-8",
    )
    assert load_scoring_config(str(custom)).version == "custom_v9"
